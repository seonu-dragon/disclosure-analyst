"""레이어1 — 공시 정형화 스키마.

## 설계 전환 (2026.07.18 실측)

기획서 초안은 "HyperCLOVA X 에 원문 + JSON 스키마를 주고 구조화 출력을 받는다" 였다.
실제로 DS005(주요사항보고서 주요정보) API 를 찔러보니 **주요 이벤트 유형은 DART 가
이미 정형 JSON 으로 준다**. 전환사채 실측: 46개 필드, 리픽싱 하한가(579원)까지 포함.

따라서 추출 전략을 둘로 나눈다:

  경로 A — API 정형 (숫자·조건 필드)
      유증·CB·BW·EB·자사주·합병·분할·감자. LLM 을 통과시키지 않는다.
      → **환각이 원천적으로 불가능**하고, 골드셋 정확도를 100% 로 주장할 수 있다.

  경로 B — LLM 추출 (API 가 못 주는 것)
      · **풋옵션·콜옵션 (조기상환청구권/매도청구권)** ← 원문 '9-1. 옵션에 관한 사항'
        에만 있고 DS005 필드에 없다. CB 분석의 1차 지표인데 API 로는 못 가져온다.
      · 자유서술 필드(리픽싱 근거 조항 원문 `act_mktprcfl_cvprc_lwtrsprc_bs` 등)
      · 정기보고서 서술·주석, 감사보고서 의견, 소송 공시
      · DS005 에 대응 API 가 없는 유형
      → HyperCLOVA X 는 여기에 집중한다.
      → 원문은 `document.xml` (rcept_no 로 zip 다운로드) 로 받는다. 실측 확인됨.

이 분리가 기획서 6장 "난제"의 절반을 구조적으로 없앤다. 남는 난제는 경로 B 쪽이다.

## 부재가 신호 (기획서 난제 #3)

`None` 을 그냥 버리지 않는다. 스키마에 필드가 정의돼 있는데 값이 없으면
"조항 부재"로 명시 기록한다 — 그래야 "풋옵션 없는 CB" 같은 질의가 성립한다.
RAG 대비 우위 논거의 핵심이라 `absent` 리스트로 따로 남긴다.
"""

from __future__ import annotations

from dataclasses import dataclass

# 공시 제목(report_nm) 키워드 → DS005 API. 위에서부터 먼저 맞는 것.
# 제목이 '[기재정정]주요사항보고서(유상증자결정)' 처럼 접두어를 다는 경우가 있어 부분일치.
TITLE_TO_API = (
    ("유무상증자결정", "pifricDecsn"),
    ("유상증자결정", "piicDecsn"),
    ("무상증자결정", "fricDecsn"),
    ("감자결정", "crDecsn"),
    ("전환사채권발행결정", "cvbdIsDecsn"),
    ("신주인수권부사채권발행결정", "bdwtIsDecsn"),
    ("교환사채권발행결정", "exbdIsDecsn"),
    # ⚠️ 이름이 직관과 반대다. 실측으로 확정:
    #    Cns(=conclusion) → **체결**, Cc(=cancel contract) → **해지**.
    #    처음엔 체결을 CcDecsn 에 붙였는데, 그러면 체결 공시를 물었을 때 해지 데이터가
    #    나온다("계약을 체결했다" 를 "해지했다" 로 답하는 정반대 오류).
    #    검증: 체결만 낸 법인 3/3 → CnsDecsn 만 응답 / 해지만 낸 법인 3/3 → CcDecsn 만 응답.
    #    키워드는 전체 제목이 아니라 **구별되는 부분 문자열**로 잡는다. 전체형만 걸면
    #    "신탁계약체결결정" 처럼 짧게 표기된 변형을 놓친다.
    ("신탁계약해지결정", "tsstkAqTrctrCcDecsn"),
    ("신탁계약체결결정", "tsstkAqTrctrCnsDecsn"),
    ("자기주식취득결정", "tsstkAqDecsn"),
    ("자기주식처분결정", "tsstkDpDecsn"),
    ("회사합병결정", "cmpMgDecsn"),
    ("회사분할결정", "cmpDvDecsn"),
)

EVENT_KIND = {
    "piicDecsn": "유상증자",
    "fricDecsn": "무상증자",
    "pifricDecsn": "유무상증자",
    "crDecsn": "감자",
    "cvbdIsDecsn": "전환사채",
    "bdwtIsDecsn": "신주인수권부사채",
    "exbdIsDecsn": "교환사채",
    "tsstkAqDecsn": "자기주식 취득",
    "tsstkDpDecsn": "자기주식 처분",
    "tsstkAqTrctrCcDecsn": "자기주식 신탁계약 해지",
    "tsstkAqTrctrCnsDecsn": "자기주식 신탁계약 체결",
    "cmpMgDecsn": "합병",
    "cmpDvDecsn": "분할",
}


def api_for(title: str) -> str | None:
    t = str(title or "")
    for keyword, api in TITLE_TO_API:
        if keyword in t:
            return api
    return None


def is_correction(title: str) -> bool:
    """정정공시 여부. 기획서 난제 #5 — 악재성 변경이 '기재정정' 제목에 숨는다."""
    return "정정" in str(title or "")


# --------------------------------------------------------------------- 값 정규화

MISSING = ("-", "", "해당사항없음", "해당없음", "없음", "N/A", "null", "None")


def num(value):
    """'3,000,000,000' → 3000000000.0 / '-' → None. 금액·주식수·비율 공통."""
    s = str(value if value is not None else "").strip().replace(",", "").rstrip("%")
    if s in MISSING:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return None if v != v else v          # NaN 방어


def text(value):
    s = str(value if value is not None else "").strip()
    return None if s in MISSING else s


def kdate(value):
    """'2026년 07월 16일' → '2026-07-16'. DS005 는 한글 날짜로 준다."""
    s = str(value or "").strip()
    if s in MISSING:
        return None
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) == 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return s


# --------------------------------------------------------------------- 필드 정의

@dataclass(frozen=True)
class Field:
    key: str            # 정규화 스키마상의 이름
    src: str            # DS005 원본 필드코드
    label: str          # 한국어 라벨 (LLM 프롬프트·응답 근거표시용)
    cast: str = "num"   # num | text | date
    signal_if_absent: bool = False   # 부재 자체가 의미를 갖는 필드인가
    # 상호배타적 항목이라 표본에서 안 보이는 게 정상인 필드.
    # 스키마 감사가 '유령'(= 이름이 틀림)으로 오인하지 않도록 표시한다.
    sparse: bool = False


# --- 사채류: CB / BW / EB 는 **공통부 + 고유부**로 나뉜다.
# 처음엔 하나의 BOND_FIELDS 로 셋을 다 덮었는데, 감사해 보니 BW 에 유령 9개, EB 에 13개가
# 나왔다. 이름이 틀린 게 아니라 **그 유형에 없는 필드를 선언**한 것이다:
#   BW·EB 는 '전환(cv_*)' 이 아니라 '행사·교환(ex_*)' 이다.
#   EB 는 리픽싱 자체가 없다(다른 회사 주식과 교환하므로).
# 유령이든 오적용이든 결과는 같다 — 없는 필드가 조용히 '부재' 로 기록돼 오답이 된다.

# 세 유형 공통.
BOND_COMMON_FIELDS = (
    Field("bondKind", "bd_knd", "사채 종류", "text"),
    # ★ bd_tm 이 **회차**다. 공시 제목에는 발행결정의 1% 에만 회차가 붙지만
    #    DS005 는 항상 준다 — 체인 연결의 발행측 식별자로 쓸 수 있다.
    Field("roundNo", "bd_tm", "회차"),
    Field("amount", "bd_fta", "발행총액"),
    Field("issueMethod", "bdis_mthn", "발행방법", "text"),
    Field("couponPct", "bd_intr_ex", "표면이자율"),
    Field("ytmPct", "bd_intr_sf", "만기이자율"),
    Field("maturity", "bd_mtd", "만기일", "date"),
    Field("subscriptionDate", "sbd", "청약일", "date"),
    Field("paymentDate", "pymd", "납입일", "date"),
    Field("boardDate", "bddd", "이사회 결의일", "date"),
    Field("regStatementRequired", "rs_sm_atn", "증권신고서 제출대상 여부", "text"),
    Field("regExemptionReason", "ex_sm_r", "증권신고서 제출면제 사유(전매제한)", "text"),
)

# 리픽싱 — CB·BW 에만 있다. EB 에는 없다(실측 확인).
REFIX_FIELDS = (
    Field("refixFloor", "act_mktprcfl_cvprc_lwtrsprc", "시가하락 시 조정 하한",
          signal_if_absent=True),
    Field("refixBasis", "act_mktprcfl_cvprc_lwtrsprc_bs", "조정 근거조항", "text"),
)

# 전환사채 고유 — 실측: 다보링크 2026-07-16
CB_FIELDS = BOND_COMMON_FIELDS + REFIX_FIELDS + (
    Field("convPrice", "cv_prc", "전환가액"),
    Field("convRatioPct", "cv_rt", "전환비율"),
    Field("convShares", "cvisstk_cnt", "전환 시 발행주식수"),
    Field("dilutionPct", "cvisstk_tisstk_vs", "기발행주식 대비 비율"),
    Field("convStart", "cvrqpd_bgd", "전환청구 시작일", "date"),
    Field("convEnd", "cvrqpd_edd", "전환청구 종료일", "date"),
    Field("issueLimitRemain", "atcsc_rmislmt", "잔여 발행한도"),
)

# 신주인수권부사채 고유 — 실측: 블루엠텍 2026-06-26
BW_FIELDS = BOND_COMMON_FIELDS + REFIX_FIELDS + (
    Field("exercisePrice", "ex_prc", "행사가액"),
    Field("exerciseRatioPct", "ex_rt", "행사비율"),
    Field("exercisePriceMethod", "ex_prc_dmth", "행사가액 산정방법", "text"),
    # ★ 분리형이면 워런트만 따로 유통된다 — 오버행 성격이 달라진다.
    Field("separableType", "bdwt_div_atn", "분리형 여부", "text"),
    Field("newSharePayment", "nstk_pym_mth", "신주대금 납입방법", "text"),
    Field("newShareKind", "nstk_isstk_knd", "신주 종류", "text"),
    Field("newShares", "nstk_isstk_cnt", "행사 시 발행주식수"),
    Field("dilutionPct", "nstk_isstk_tisstk_vs", "기발행주식 대비 비율"),
    Field("exerciseStart", "expd_bgd", "행사 시작일", "date"),
    Field("exerciseEnd", "expd_edd", "행사 종료일", "date"),
    Field("issueLimitRemain", "atcsc_rmislmt", "잔여 발행한도"),
)

# 교환사채 고유 — 실측: 베뉴지 2026-07-16 (삼성전자 주식과 교환하는 EB).
# EB 는 **발행사 신주가 아니라 보유 중인 타사 주식**과 바꾼다 → 발행사 희석이 없다.
EB_FIELDS = BOND_COMMON_FIELDS + (
    Field("exchangePrice", "ex_prc", "교환가액"),
    Field("exchangeRatioPct", "ex_rt", "교환비율"),
    Field("exchangePriceMethod", "ex_prc_dmth", "교환가액 산정방법", "text"),
    Field("exchangeTarget", "extg", "교환 대상", "text"),
    Field("exchangeTargetShares", "extg_stkcnt", "교환 대상 주식수"),
    Field("exchangeTargetPct", "extg_tisstk_vs", "교환대상 발행주식 대비 비율"),
    Field("exchangeStart", "exrqpd_bgd", "교환청구 시작일", "date"),
    Field("exchangeEnd", "exrqpd_edd", "교환청구 종료일", "date"),
)


# --- 증자: 유상과 무상은 필드가 거의 겹치지 않는다. 하나로 묶었더니 유증에 유령 11개,
# 무증에 5개가 나왔다.
#
# ⚠️ **유상증자 API 는 생각보다 빈약하다.** 실측 표본에서 채워지는 건 6개뿐이고,
#    **발행가액·청약일·납입일·상장예정일이 없다.** 그 값들은 DS005 가 아니라
#    거래소의 「유상증자1차발행가액결정」·「최종발행가액확정」 공시에 있다
#    (chain.py 의 `parse_issue_price` 가 담당). 두 소스를 합쳐야 유증 그림이 완성된다.
RIGHTS_ISSUE_FIELDS = (
    Field("newShares", "nstk_ostk_cnt", "신주 수(보통주)"),
    Field("sharesBefore", "bfic_tisstk_ostk", "증자 전 발행주식수(보통주)"),
    Field("parValue", "fv_ps", "주당 액면가"),
    # 제3자배정 / 주주배정 / 일반공모 — 배정 방식이 곧 지배구조 시그널이다.
    Field("method", "ic_mthn", "증자 방식", "text"),
    Field("shortSaleRestricted", "ssl_at", "공매도 제한 해당 여부", "text"),
)

# 무상증자 — 실측 8건. 배정기준일·1주당 배정주식수·상장예정일이 핵심이고 유증엔 없다.
BONUS_ISSUE_FIELDS = (
    Field("newShares", "nstk_ostk_cnt", "신주 수(보통주)"),
    Field("newSharesOther", "nstk_estk_cnt", "신주 수(기타주)"),
    Field("sharesBefore", "bfic_tisstk_ostk", "증자 전 발행주식수(보통주)"),
    Field("sharesBeforeOther", "bfic_tisstk_estk", "증자 전 발행주식수(기타주)"),
    Field("parValue", "fv_ps", "주당 액면가"),
    Field("recordDate", "nstk_asstd", "신주배정 기준일", "date"),
    # ★ 무상증자의 핵심 숫자. "1주당 0.3주" 같은 형태.
    Field("sharesPerShare", "nstk_ascnt_ps_ostk", "1주당 신주배정 주식수(보통주)"),
    Field("sharesPerShareOther", "nstk_ascnt_ps_estk", "1주당 신주배정 주식수(기타주)"),
    Field("dividendFrom", "nstk_dividrk", "신주 배당기산일", "date"),
    Field("listingDate", "nstk_lstprd", "신주 상장예정일", "date"),
    Field("boardDate", "bddd", "이사회 결의일", "date"),
)

# 자금조달 목적 — 유증·CB 공통. 합계가 총 조달금액이고, 구성비가 곧 시그널이다
# (시설자금 위주 vs 채무상환 위주는 시장 반응이 다르다 → 기획서 레이어2 조건부 분해).
# 한 공시는 보통 1~2개 목적만 채운다. 개별 필드의 낮은 충전율은 결측이 아니라 정상이며,
# 실제 지표는 합계(fundingTotal)와 구성비(fundingMix)다 — 둘 다 100% 로 채워진다.
FUNDING_FIELDS = (
    Field("fundFacility", "fdpp_fclt", "시설자금", sparse=True),
    Field("fundAcquisition", "fdpp_bsninh", "영업양수자금", sparse=True),
    Field("fundOperating", "fdpp_op", "운영자금", sparse=True),
    Field("fundDebtRepay", "fdpp_dtrp", "채무상환자금", sparse=True),
    Field("fundAffiliate", "fdpp_ocsa", "타법인 증권취득자금", sparse=True),
    Field("fundOther", "fdpp_etc", "기타자금", sparse=True),
)

# --- 자기주식: 취득 / 처분 / 신탁계약은 **필드 집합이 서로 다르다.**
# 처음엔 하나로 묶었는데, 그 바람에 `aq_pd_bgd`(취득 시작일) 처럼 존재하지도 않는 필드를
# 선언해 두고 있었다. 없는 필드는 조용히 None → '부재' 로 기록되므로 **버그가 데이터처럼
# 보인다** ("이 회사는 취득기간을 공시하지 않았다" 는 그럴듯한 오답). 실측으로 분리했다.

# 자기주식 취득 (tsstkAqDecsn) — 실측: 카스 2026-06-10, 29필드
TREASURY_ACQ_FIELDS = (
    Field("sharesPlanned", "aqpln_stk_ostk", "취득예정 주식수(보통주)"),
    Field("amountPlanned", "aqpln_prc_ostk", "취득예정 금액(보통주)"),
    Field("startDate", "aqexpd_bgd", "취득 예상 시작일", "date"),
    Field("endDate", "aqexpd_edd", "취득 예상 종료일", "date"),
    Field("purpose", "aq_pp", "취득 목적", "text"),
    Field("method", "aq_mth", "취득 방법", "text"),
    Field("broker", "cs_iv_bk", "위탁투자중개업자", "text"),
    Field("heldWithinDividend", "aq_wtn_div_ostk", "배당가능이익 범위내 기보유 자기주식"),
    Field("heldWithinDividendPct", "aq_wtn_div_ostk_rt", "배당가능이익 범위내 기보유 비율"),
    Field("heldOther", "eaq_ostk", "기타취득 기보유 자기주식"),
    Field("heldOtherPct", "eaq_ostk_rt", "기타취득 기보유 비율"),
    Field("decisionDate", "aq_dd", "취득 결정일", "date"),
    Field("dailyOrderLimit", "d1_prodlm_ostk", "1일 매수주문 수량한도"),
)

# 자기주식 처분 (tsstkDpDecsn) — 실측: 대구백화점 2026-07-15, 32필드
TREASURY_DISP_FIELDS = (
    Field("disposalShares", "dppln_stk_ostk", "처분예정 주식수(보통주)"),
    Field("disposalUnitPrice", "dpstk_prc_ostk", "처분 단가(보통주)"),
    Field("disposalAmount", "dppln_prc_ostk", "처분예정 금액(보통주)"),
    Field("startDate", "dpprpd_bgd", "처분 예상 시작일", "date"),
    Field("endDate", "dpprpd_edd", "처분 예상 종료일", "date"),
    Field("purpose", "dp_pp", "처분 목적", "text"),
    Field("methodOtc", "dp_m_otc", "장외처분 주식수"),
    Field("decisionDate", "dp_dd", "처분 결정일", "date"),
    Field("heldWithinDividend", "aq_wtn_div_ostk", "배당가능이익 범위내 기보유 자기주식"),
    Field("heldWithinDividendPct", "aq_wtn_div_ostk_rt", "배당가능이익 범위내 기보유 비율"),
)

# 자기주식 신탁계약 **체결** (tsstkAqTrctrCnsDecsn) — 실측 10건.
# 신탁계약 체결은 "자사주를 사겠다" 는 예고이고, 해지는 그 반대 방향의 사건이다.
# 두 개를 섞으면 정반대 의미가 되므로 스키마를 분리했다.
TRUST_CONCLUDE_FIELDS = (
    Field("contractAmount", "ctr_prc", "계약금액"),
    Field("contractStart", "ctr_pd_bgd", "계약 시작일", "date"),
    Field("contractEnd", "ctr_pd_edd", "계약 종료일", "date"),
    Field("contractPurpose", "ctr_pp", "계약 목적", "text"),
    Field("broker", "cs_iv_bk", "위탁투자중개업자", "text"),
    Field("trustee", "ctr_cns_int", "계약체결 기관", "text"),
    Field("contractDate", "ctr_cns_prd", "계약체결 예정일", "date"),
    Field("heldWithinDividend", "aq_wtn_div_ostk", "배당가능이익 범위내 기보유 자기주식"),
    Field("heldWithinDividendPct", "aq_wtn_div_ostk_rt", "배당가능이익 범위내 기보유 비율"),
    Field("heldOther", "eaq_ostk", "기타취득 기보유 자기주식", sparse=True),
    Field("heldOtherPct", "eaq_ostk_rt", "기타취득 기보유 비율", sparse=True),
    Field("boardDate", "bddd", "이사회 결의일", "date"),
)

# 자기주식 신탁계약 **해지** (tsstkAqTrctrCcDecsn) — 실측 10건.
# `*_bfcc`(해지 전) · `cc_*`(해지) 접두어가 해지 이벤트의 표시다.
TRUST_CANCEL_FIELDS = (
    Field("contractAmountBeforeCancel", "ctr_prc_bfcc", "해지 전 계약금액"),
    Field("contractStartBeforeCancel", "ctr_pd_bfcc_bgd", "해지 전 계약 시작일", "date"),
    Field("contractEndBeforeCancel", "ctr_pd_bfcc_edd", "해지 전 계약 종료일", "date"),
    Field("cancelPurpose", "cc_pp", "해지 목적", "text"),
    Field("trustee", "cc_int", "해지 기관", "text"),
    Field("cancelDate", "cc_prd", "해지일", "date"),
    # 해지 시 현금으로 돌려받는지, 사들인 자사주를 실물로 받는지 — 결과가 다르다.
    Field("returnMethod", "tp_rm_atcc", "해지 시 반환 방법", "text", sparse=True),
    Field("heldWithinDividend", "aq_wtn_div_ostk", "배당가능이익 범위내 기보유 자기주식"),
    Field("heldWithinDividendPct", "aq_wtn_div_ostk_rt", "배당가능이익 범위내 기보유 비율"),
    Field("boardDate", "bddd", "이사회 결의일", "date"),
)

# 회사합병 (cmpMgDecsn) — 실측: 삼영무역 2026-07-16, 68필드
MERGER_FIELDS = (
    Field("mergeMethod", "mg_mth", "합병 방법(존속·소멸회사)", "text"),
    # 소규모·간이합병은 주주총회 없이 이사회 결의로 가능하다 → 절차 강도의 지표.
    Field("mergeType", "mg_stn", "합병 형태", "text"),
    Field("mergePurpose", "mg_pp", "합병 목적", "text"),
    Field("mergeRatio", "mg_rt", "합병 비율", "text"),
    Field("mergeRatioBasis", "mg_rt_bs", "합병비율 산출근거", "text"),
    Field("counterparty", "mgptncmp_cmpnm", "합병 상대회사", "text"),
    Field("counterpartyBusiness", "mgptncmp_mbsn", "상대회사 주요사업", "text"),
    # 계열사·자회사 간 합병인지가 이해상충 논란의 출발점이다.
    Field("counterpartyRelation", "mgptncmp_rl_cmpn", "상대회사와의 관계", "text"),
    # 외부평가를 받지 않은 합병은 비율 산정 공정성 시비가 붙는다.
    Field("externalValuation", "exevl_atn", "외부평가 여부", "text", signal_if_absent=True),
    Field("externalValuationBasis", "exevl_bs_rs", "외부평가 근거·사유", "text"),
    Field("backdoorListing", "bdlst_atn", "우회상장 해당 여부", "text"),
    Field("appraisalRight", "popt_ctr_atn", "주식매수청구권 관련", "text"),
    Field("regStatementRequired", "rs_sm_atn", "증권신고서 제출대상 여부", "text"),
    Field("regExemptionReason", "ex_sm_r", "증권신고서 제출면제 사유", "text"),
    # 상대회사 재무 — 합병 규모를 자기 재무와 견줄 수 있게 한다.
    Field("cpTotalAssets", "rbsnfdtl_tast", "상대회사 총자산"),
    Field("cpTotalLiabilities", "rbsnfdtl_tdbt", "상대회사 총부채"),
    Field("cpTotalEquity", "rbsnfdtl_teqt", "상대회사 총자본"),
    Field("cpCapital", "rbsnfdtl_cpt", "상대회사 자본금"),
    Field("cpSales", "rbsnfdtl_sl", "상대회사 매출액"),
    Field("cpNetIncome", "rbsnfdtl_nic", "상대회사 당기순이익"),
    # 일정 — 합병기일 전후가 이벤트 윈도우 기준점이 된다.
    Field("contractDate", "mgsc_mgctrd", "합병계약일", "date"),
    Field("recordDate", "mgsc_shddstd", "주주확정 기준일", "date"),
    Field("dissentStart", "mgsc_mgop_rcpd_bgd", "합병반대 의사통지 시작일", "date"),
    Field("dissentEnd", "mgsc_mgop_rcpd_edd", "합병반대 의사통지 종료일", "date"),
    Field("creditorObjectionStart", "mgsc_cdobprpd_bgd", "채권자 이의제출 시작일", "date"),
    Field("creditorObjectionEnd", "mgsc_cdobprpd_edd", "채권자 이의제출 종료일", "date"),
    Field("mergeDate", "mgsc_mgdt", "합병기일", "date"),
    Field("reportMeetingDate", "mgsc_ergmd", "종료보고 총회일", "date"),
    Field("registrationDate", "mgsc_mgrgsprd", "합병등기 예정일", "date"),
    Field("boardDate", "bddd", "이사회 결의일", "date"),
)

# 회사분할 (cmpDvDecsn) — 실측: 토비스 2025-11-05 (카지노 디스플레이 존속 / 차량용 전장
# 디스플레이를 '네오뷰' 로 분할).
#
# ⚠️ 표본 확보가 까다로웠던 이유: **정정공시는 최근에 뜨지만 원 결정은 과거**다.
#    좁은 창으로 event_detail 을 부르면 0건이 나온다(처음에 6건 중 5건이 그래서 실패했다).
#    corp_code 경로는 기간 제한이 없으므로 **넓게 잡아 조회할 것**.
#
# ★ 인적분할 vs 물적분할 구분이 이 이벤트의 핵심이다.
#   물적분할은 신설회사가 100% 자회사가 되고 기존 주주는 신주를 받지 못한다
#   (모회사 주주가치 훼손 논란의 출발점). 인적분할은 지분율대로 신주를 배정받는다.
#   → `abcr_*`(신주 배정) 필드의 존재 여부가 그 표시다. sparse 로 두고 파생값으로 노출한다.
SPLIT_FIELDS = (
    Field("splitMethod", "dv_mth", "분할 방법", "text"),
    Field("splitPurpose", "dv_impef", "분할 목적·기대효과", "text"),
    Field("splitRatioText", "dv_rt", "분할비율(서술)", "text"),
    Field("splitRatioPct", "abcr_crrt", "분할비율(%)", sparse=True),
    Field("transferredBusiness", "dv_trfbsnprt_cn", "분할대상 사업부문", "text"),
    # 존속회사
    Field("survivingName", "atdv_excmp_cmpnm", "분할 후 존속회사", "text"),
    Field("survivingBusiness", "atdv_excmp_mbsn", "존속회사 주요사업", "text"),
    Field("survivingSales", "atdv_excmp_exbsn_rsl", "존속회사 사업 매출"),
    Field("survivingAssets", "atdvfdtl_tast", "존속회사 총자산"),
    Field("survivingLiabilities", "atdvfdtl_tdbt", "존속회사 총부채"),
    Field("survivingEquity", "atdvfdtl_teqt", "존속회사 총자본"),
    Field("survivingCapital", "atdvfdtl_cpt", "존속회사 자본금"),
    Field("survivingBaseDate", "atdvfdtl_std", "존속회사 재무 기준일", "date"),
    # 신설회사
    Field("newCoName", "dvfcmp_cmpnm", "분할신설회사", "text"),
    Field("newCoBusiness", "dvfcmp_mbsn", "신설회사 주요사업", "text"),
    Field("newCoSales", "dvfcmp_nbsn_rsl", "신설회사 사업 매출", sparse=True),
    Field("newCoListed", "dvfcmp_rlst_atn", "신설회사 재상장 여부", "text"),
    Field("newCoAssets", "ffdtl_tast", "신설회사 총자산"),
    Field("newCoLiabilities", "ffdtl_tdbt", "신설회사 총부채"),
    Field("newCoEquity", "ffdtl_teqt", "신설회사 총자본"),
    Field("newCoCapital", "ffdtl_cpt", "신설회사 자본금"),
    Field("newCoBaseDate", "ffdtl_std", "신설회사 재무 기준일", "date"),
    # 주주 배정 — 인적분할에만 있다.
    Field("allocationRecordDate", "abcr_nstkasstd", "신주배정 기준일", "date", sparse=True),
    Field("allocationCondition", "abcr_nstkascnd", "신주배정 조건", "text", sparse=True),
    Field("allocationProRata", "abcr_shstkcnt_rt_at_rs", "지분비례 배정 여부", "text", sparse=True),
    Field("newShareListing", "abcr_nstklstprd", "신주 상장예정일", "date", sparse=True),
    Field("tradingHaltStart", "abcr_trspprpd_bgd", "매매거래정지 시작일", "date", sparse=True),
    Field("tradingHaltEnd", "abcr_trspprpd_edd", "매매거래정지 종료일", "date", sparse=True),
    # 일정
    Field("shareholderMeeting", "gmtsck_prd", "주주총회 예정일", "date"),
    Field("splitDate", "dvdt", "분할기일", "date"),
    Field("registrationDate", "dvrgsprd", "분할등기 예정일", "date"),
    Field("boardDate", "bddd", "이사회 결의일", "date"),
    Field("regExemptionReason", "ex_sm_r", "증권신고서 제출면제 사유", "text", sparse=True),
)


FIELDS_BY_API = {
    "cvbdIsDecsn": CB_FIELDS + FUNDING_FIELDS,
    "bdwtIsDecsn": BW_FIELDS + FUNDING_FIELDS,
    "exbdIsDecsn": EB_FIELDS + FUNDING_FIELDS,
    "piicDecsn": RIGHTS_ISSUE_FIELDS + FUNDING_FIELDS,
    "fricDecsn": BONUS_ISSUE_FIELDS,          # 무상증자는 조달자금이 없다
    "pifricDecsn": RIGHTS_ISSUE_FIELDS + BONUS_ISSUE_FIELDS + FUNDING_FIELDS,
    "tsstkAqDecsn": TREASURY_ACQ_FIELDS,
    "tsstkDpDecsn": TREASURY_DISP_FIELDS,
    "tsstkAqTrctrCcDecsn": TRUST_CANCEL_FIELDS,
    "tsstkAqTrctrCnsDecsn": TRUST_CONCLUDE_FIELDS,
    "cmpMgDecsn": MERGER_FIELDS,
    "cmpDvDecsn": SPLIT_FIELDS,
}

_CASTS = {"num": num, "text": text, "date": kdate}


def normalize(api: str, row: dict) -> dict:
    """DS005 원본 행 → 정규화 스키마.

    돌려주는 구조:
        values  : 값이 있는 필드
        absent  : 스키마에 있는데 값이 없는 필드 (부재가 신호 — 난제 #3)
        labels  : key → 한국어 라벨 (응답 근거 표시용)
        raw     : 원본 (검증·원문대조용으로 버리지 않는다)
    """
    fields = FIELDS_BY_API.get(api, ())
    values: dict = {}
    absent: list[str] = []
    labels: dict[str, str] = {}

    for f in fields:
        labels[f.key] = f.label
        parsed = _CASTS[f.cast](row.get(f.src))
        if parsed is None:
            absent.append(f.key)
        else:
            values[f.key] = parsed

    # 파생값 — 원본에 없지만 분석의 1차 지표.
    funding_total = sum(
        v for k, v in values.items()
        if k.startswith("fund") and isinstance(v, (int, float))
    )
    if funding_total:
        values["fundingTotal"] = funding_total
        labels["fundingTotal"] = "자금조달 총액"
        labels["fundingMix"] = "자금조달 목적 구성비(%)"
        # 조달 목적 구성비 — 채무상환 비중이 높을수록 악재로 읽히는 게 통설.
        values["fundingMix"] = {
            labels[k]: round(v / funding_total * 100, 1)
            for k, v in values.items()
            if k.startswith("fund") and k != "fundingTotal" and isinstance(v, (int, float))
        }

    # 희석률이 API 에 없으면(유증) 직접 계산한다.
    if "dilutionPct" not in values:
        new = values.get("newShares")
        before = values.get("sharesBefore")
        if new and before:
            values["dilutionPct"] = round(new / before * 100, 2)
            labels["dilutionPct"] = "희석률(신주/기존 발행주식)"

    # 분할: 기존 주주에게 신주가 배정되는가 = 인적분할 / 물적분할의 갈림길.
    # 물적분할이면 신설회사가 100% 자회사가 되고 기존 주주는 신주를 못 받는다
    # (모회사 주주가치 훼손 논란). **추정하지 않고 배정 필드의 존재만 사실로 기록한다** —
    # 유형 명칭은 원문 표현이 제각각이라 단정하면 틀린다.
    if api == "cmpDvDecsn":
        alloc = any(k in values for k in
                    ("allocationRecordDate", "allocationCondition", "splitRatioPct"))
        values["shareholderAllocation"] = alloc
        labels["shareholderAllocation"] = "기존 주주 신주배정 여부(인적분할 표시)"

    # 신설회사 부채비율 — 분할 후 재무 건전성의 1차 지표.
    nd, ne = values.get("newCoLiabilities"), values.get("newCoEquity")
    if nd is not None and ne:
        values["newCoDebtRatio"] = round(nd / ne * 100, 1)
        labels["newCoDebtRatio"] = "신설회사 부채비율"

    # 합병 상대회사 부채비율 — 이 API 만으로 계산 가능한 유일한 재무 지표다.
    # (인수 주체의 재무는 응답에 없어 규모 비교는 별도 조회가 필요하다.)
    debt, equity = values.get("cpTotalLiabilities"), values.get("cpTotalEquity")
    if debt is not None and equity:
        values["cpDebtRatio"] = round(debt / equity * 100, 1)
        labels["cpDebtRatio"] = "상대회사 부채비율(부채/자본)"

    # 리픽싱 하한의 의미: 전환가 대비 몇 % 까지 내려갈 수 있는가.
    floor, conv = values.get("refixFloor"), values.get("convPrice")
    if floor and conv:
        values["refixFloorPct"] = round(floor / conv * 100, 1)
        labels["refixFloorPct"] = "리픽싱 하한 / 전환가"

    return {
        "eventKind": EVENT_KIND.get(api, api),
        "api": api,
        "values": values,
        "absent": absent,
        "labels": labels,
        "raw": row,
    }
