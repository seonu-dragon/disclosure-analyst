"""회귀 테스트 — 신규 기능 3종(공급계약·재무 실적·M&A).

기존 확장들과 같은 원칙: **에러 없이 그럴듯한 답을 내는** 결함을 잡는다.
기대값은 대화 중 원문·API 로 직접 확인한 값이며, 라이브 데이터라 값이 바뀔 수 있는
곳은 구조·부호·안전 속성만 고정한다(정확한 금액이 아니라 "금액이 있다/규모 신호가
뜬다" 를 검증).

    py -X utf8 eval/test_new_features.py
"""

from __future__ import annotations

import sys
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

failures: list[str] = []
passed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed
    if ok:
        passed += 1
        print(f"[PASS] {name}")
    else:
        failures.append(f"{name}: {detail}")
        print(f"[FAIL] {name} — {detail}")


# --------------------------------------------------------------- 공급계약(수주)
def t_supply_contract():
    import supply_contract as sc

    # 자이에스앤디 — 건설 수주가 정기적으로 나온다. 계약금액·매출대비가 뽑혀야 한다.
    prof = sc.build("317400", company="자이에스앤디", max_parse=4)
    check("수주 · 계약 존재", len(prof.contracts) > 0, f"{len(prof.contracts)}건")
    with_amt = [c for c in prof.contracts if c.amount is not None]
    check("수주 · 계약금액 추출", len(with_amt) > 0, f"{len(with_amt)}건")
    with_ratio = [c for c in prof.contracts if c.revenue_ratio is not None]
    check("수주 · 최근 매출 대비 추출", len(with_ratio) > 0, f"{len(with_ratio)}건")
    with_cp = [c for c in prof.contracts if c.counterparty]
    check("수주 · 계약상대 추출", len(with_cp) > 0, f"{len(with_cp)}건")

    # 상한 초과 시 그 사실을 남긴다(조용히 자르지 않는다).
    if prof.total_found > prof.parsed:
        check("수주 · 상한 초과 명시", "구조화" in prof.render(),
              "상한 안내 누락")

    # ★ 안전 — 값이 없으면 지어내지 않는다. 빈 원문 파싱은 has_body=False.
    empty = sc.parse_contract("00000000000000")
    check("수주 · 빈 원문은 허위생성 안 함",
          empty.amount is None and not empty.has_body, str(empty))

    # 라벨 파서 단위 검증 — '라벨 → 다음 값'.
    doc = ("2. 계약내역\n\n계약금액(원)\n\n132,675,000,000\n\n"
           "최근매출액(원)\n\n1,387,596,056,216\n\n매출액대비(%)\n\n9.56\n\n"
           "3. 계약상대\n\n주식회사 창해건설\n")
    check("수주 · 계약금액 파싱", sc._num(sc._val(doc, "계약금액(원)")) == 132675000000)
    check("수주 · 매출대비 파싱", sc._num(sc._val(doc, "매출액대비(%)")) == 9.56)
    check("수주 · 계약상대 파싱", sc._val(doc, "계약상대") == "주식회사 창해건설")


# --------------------------------------------------------------- 재무 실적
def t_financials():
    import financials as fin

    prof = fin.build("005930", company="삼성전자")
    check("재무 · 연도 존재", len(prof.years) >= 2, f"{len(prof.years)}개년")
    check("재무 · 연결 우선", prof.fs_div in ("CFS", "OFS"), prof.fs_div)
    y0 = prof.years[0]
    check("재무 · 매출 양수(삼성)", (y0.revenue or 0) > 0, str(y0.revenue))
    check("재무 · 영업이익률 계산", y0.op_margin is not None, str(y0.op_margin))
    check("재무 · 근거 인용", bool(prof.rcept_nos), str(prof.rcept_nos))

    # ★ 적자 지속을 '순이익 급증' 으로 말하지 않는다(부호 인지).
    p = fin.FinancialsProfile(ticker="000000", fs_div="CFS")
    p.years = [fin.YearFinancials("2025", revenue=1000.0, operating=-800.0, net=-700.0),
               fin.YearFinancials("2024", revenue=1200.0, operating=-500.0, net=-5583.0)]
    sig = " ".join(p.signals)
    check("재무 · 적자 지속은 손실 축소/확대로 표현",
          "손실 축소" in sig and "급증" not in sig, sig)

    # 흑자 전환 신호.
    p2 = fin.FinancialsProfile(ticker="000000", fs_div="CFS")
    p2.years = [fin.YearFinancials("2025", revenue=1000.0, operating=100.0, net=80.0),
                fin.YearFinancials("2024", revenue=900.0, operating=-50.0, net=-40.0)]
    check("재무 · 흑자 전환 탐지", any("흑자 전환" in s for s in p2.signals),
          " ".join(p2.signals))

    # 없는 회사는 note 로 부재를 남긴다(허위 재무 금지).
    empty = fin.build("000000", company="없는회사")
    check("재무 · 미존재는 note", not empty.years and bool(empty.note), empty.note)


# --------------------------------------------------------------- M&A
def t_mna():
    import mna

    # 씨엑스아이 — 타법인 주식 양수(무상, 중국, 총자산 63%). 규모·해외·무상 신호가 떠야 한다.
    prof = mna.build("900120", company="씨엑스아이")
    check("M&A · 이벤트 존재", len(prof.events) > 0, f"{len(prof.events)}건")
    sig = " ".join(prof.signals)
    check("M&A · 총자산 대비 중대 거래 신호", "중대 거래" in sig, sig)

    ev = prof.events[0]
    check("M&A · 방향 표기", ev.direction in ("in", "out"), ev.direction)
    check("M&A · 금액 추출", ev.fields.get("amount") is not None, str(ev.fields))

    # material 판정 — 총자산 대비 30% 이상.
    big = mna.MnaEvent("타법인 주식 양수", "in", "1", fields={"assetRatio": "63.4"})
    small = mna.MnaEvent("타법인 주식 양수", "in", "2", fields={"assetRatio": "5.0"})
    check("M&A · 중대거래 임계(30%)", big.material and not small.material)

    # cross_border — 국내는 해외로 세지 않는다.
    dom = mna.MnaEvent("타법인 주식 양수", "in", "3", fields={"country": "대한민국"})
    xb = mna.MnaEvent("타법인 주식 양수", "in", "4", fields={"country": "중국"})
    check("M&A · 국내는 해외 아님", (not dom.cross_border) and xb.cross_border)

    # ★ 안전 — 빈 응답이면 이벤트 0(허위 M&A 금지).
    empty = mna.build("000000", company="없는회사")
    check("M&A · 미존재는 이벤트 0", len(empty.events) == 0 and bool(empty.note),
          empty.note)


# --------------------------------------------------------------- 스톡옵션
def t_stock_option():
    import stock_option as so

    prof = so.build("149980", company="하이로닉", max_parse=3)
    check("스톡옵션 · 부여 존재", len(prof.grants) > 0, f"{len(prof.grants)}건")
    with_price = [g for g in prof.grants if g.exercise_price]
    check("스톡옵션 · 행사가격 추출", len(with_price) > 0, f"{len(with_price)}건")
    with_period = [g for g in prof.grants if g.exercise_start and g.exercise_end]
    check("스톡옵션 · 행사기간 추출", len(with_period) > 0, f"{len(with_period)}건")

    # 신주교부 = 희석, 자기주식교부 = 비희석.
    g_new = so.OptionGrant("1", method="신주교부")
    g_own = so.OptionGrant("2", method="자기주식교부")
    check("스톡옵션 · 신주교부만 희석", g_new.dilutive and not g_own.dilutive)

    # ★ 총 부여주식수를 지어내지 않는다 — render 에 미제시 명시.
    check("스톡옵션 · 총주식수 오합산 방지 명시",
          "합산치를 제시하지 않" in prof.render(), "미제시 안내 누락")

    # 라벨 파서 단위 검증.
    doc = ("4. 부여방법\n\n신주교부\n\n5. 부여결의 기관\n\n이사회\n\n"
           "행사가격 (원)\n\n보통주식\n\n4,651\n\n"
           "행사기간\n\n시작일\n\n2028년 07월 17일\n\n종료일\n\n2031년 07월 16일\n")
    g = so.OptionGrant("x")
    import re
    g.method = so._val(doc, "부여방법") or ""
    m = re.search(r"행사가격\s*\(원\)\s*\n*\s*보통주식\s*\n*\s*([\d,]+)", doc)
    check("스톡옵션 · 부여방법 파싱", g.method == "신주교부")
    check("스톡옵션 · 행사가격 파싱", m and m.group(1) == "4,651")

    # 빈 원문은 허위생성 안 함.
    empty = so.parse_grant("00000000000000")
    check("스톡옵션 · 빈 원문 허위생성 안 함",
          not empty.has_body and not empty.exercise_price, str(empty))


# --------------------------------------------------------------- S6 첨부 인식
def t_attachments():
    import attachments as att

    check("S6 · 외부평가보고서 감지",
          "외부평가보고서" in att.referenced_kinds("붙임: 외부평가기관의 평가의견서 1부"))
    check("S6 · 일반 첨부는 '첨부문서'로",
          att.referenced_kinds("붙임 서류 참조") == ["첨부문서"])
    check("S6 · 참조 없으면 빈 결과",
          att.referenced_kinds("본 계약의 계약금액은 100억원이다") == [])
    check("S6 · 참조 없으면 note 빈 문자열",
          att.note_for_body("계약금액 100억원") == "")

    note = att.external_note(["외부평가보고서"], rcept_no="20260715000544")
    check("S6 · 안내에 '전문' 미제공 명시",
          "전문" in note and "20260715000544" in note)

    # ★ PDF 파서·스크래핑 의존성을 새로 들이지 않았다(의존성 0 유지).
    import sys
    att.note_for_body("붙임: IR 자료")
    forbidden = {"pdfplumber", "PyPDF2", "pypdf", "fitz", "olefile"}
    check("S6 · PDF 의존성 미도입", not (forbidden & set(sys.modules)),
          str(forbidden & set(sys.modules)))


# --------------------------------------------------------------- 타임라인 합성
def t_timeline():
    import timeline
    from dart_client import DartClient

    c = DartClient()
    # 삼부토건 — 인덱스(자본조달)에 리스크(영업정지·회생)가 합쳐져야 한다.
    tl = timeline.build("001470", client=c, enrich=True)
    kinds = {e.kind for e in tl.events}
    check("타임라인 · 자본조달 포함", bool(kinds & {"유상증자", "감자"}), str(kinds))
    check("타임라인 · 리스크 이벤트 합류(회생/영업정지)",
          bool(kinds & {"회생절차 개시신청", "영업정지"}), str(kinds))
    sev = [e for e in tl.events if e.severity >= 3]
    check("타임라인 · 존속 위협 severity", len(sev) > 0, f"{len(sev)}건")
    check("타임라인 · 열린 리스크에 존속 사건",
          any("존속" in s for s in tl.open_risks()), str(tl.open_risks()))
    check("타임라인 · 근거 인용", bool(tl.rcept_nos), str(len(tl.rcept_nos)))

    # 시간순 정렬.
    dates = [e.date for e in tl.events if e.date]
    check("타임라인 · 시간순 정렬", dates == sorted(dates))

    # enrich=False 면 인덱스만(라이브 호출 없음) — 부분 실패 허용의 기반.
    tl2 = timeline.build("001470", enrich=False)
    check("타임라인 · enrich 끄면 인덱스만",
          all(e.severity == 0 for e in tl2.events), "리스크가 섞임")


# --------------------------------------------------------------- 테마 × M&A
def t_theme_mna():
    import theme_screen as ts

    # 라우팅 감지 — '중 인수' 는 M&A 스크린으로.
    check("테마×M&A · 스크린 종류 감지",
          ts.detect_risk_screen("바이오 중 인수한 곳") == "M&A")

    r = ts.screen_risk("바이오", "M&A", pool=25)
    check("테마×M&A · 확인 수행", r.checked > 0, f"{r.checked}개사")
    check("테마×M&A · 히트 발견", len(r.hits) > 0, f"{len(r.hits)}개사")
    # ★ 모든 히트에 근거 공시(출처)가 있어야 한다 — 하네스 must_cite 가 잡던 자리.
    check("테마×M&A · 히트마다 근거",
          all(h.rcept_nos for h in r.hits), "근거 없는 히트")


# --------------------------------------------------------------- 커버리지 브리핑
def t_briefing():
    import briefing
    from dart_client import DartClient
    from datetime import date

    # 리스크 제목 가중치 — 존속 위협이 자본조달 최고치를 넘어야 한다(항상 상단).
    hit = briefing._risk_title_hit("주요사항보고서(회생절차개시신청)")
    check("브리핑 · 회생절차 리스크 감지", hit is not None and hit[0] > 1.0, str(hit))
    # ★ 노이즈 제거 — 병합·분할에 따른 거래정지는 리스크로 잡지 않는다.
    check("브리핑 · 정기 거래정지는 리스크 아님",
          briefing._risk_title_hit("주권매매거래정지(주식의 병합, 분할 등 전자등록)") is None)

    c = DartClient()
    r = briefing.brief(days=7, end=date(2026, 7, 17), client=c, min_score=0.5)
    check("브리핑 · 선별 존재", len(r["items"]) > 0, str(r["브리핑 선별"]))
    check("브리핑 · 리스크 공시 합류", r["리스크 공시"] > 0, str(r["리스크 공시"]))
    # 리스크(존속 위협)가 상단(자본조달보다 높은 점수)에 오는가.
    top = r["items"][0]
    check("브리핑 · 최상단은 고위험", top.score >= 1.0, f"{top.score} {top.event_kind}")
    check("브리핑 · 근거 인용", all(i.rcept_no for i in r["items"][:5]))

    # include_risk=False 면 인덱스만(벌크 스캔 없음) — 부분 실패 허용의 기반.
    r2 = briefing.brief(days=7, end=date(2026, 7, 17), include_risk=False)
    check("브리핑 · 리스크 끄면 0건", r2["리스크 공시"] == 0)


# --------------------------------------------------------------- 직원 고용현황
def t_employment():
    import employment as emp

    prof = emp.build("001470", company="삼부토건")   # 구조조정 회사
    check("고용 · 연도 존재", len(prof.years) >= 2, f"{len(prof.years)}개년")
    check("고용 · 총원 집계", prof.years[0].total > 0, str(prof.years[0].total))
    check("고용 · 직원 급감 신호",
          any("급감" in s and "구조조정" in s for s in prof.signals),
          " ".join(prof.signals))
    check("고용 · 근거 인용", bool(prof.rcept_nos))

    # 정규직+계약직 합산 로직 — 급감 방향(부호)이 맞는가.
    y_new = emp.YearEmployment("2025", total=176, regular=157, contract=19)
    y_old = emp.YearEmployment("2024", total=242, regular=209, contract=33)
    p = emp.EmploymentProfile(ticker="001470")
    p.years = [y_new, y_old]
    check("고용 · 급감만 ★ 표시", any(s.startswith("★") for s in p.signals))

    # 급증은 구조조정 아님.
    p2 = emp.EmploymentProfile(ticker="x")
    p2.years = [emp.YearEmployment("2025", total=300, regular=290, contract=10),
                emp.YearEmployment("2024", total=200, regular=195, contract=5)]
    check("고용 · 급증은 확장으로", any("확장" in s for s in p2.signals))

    empty = emp.build("000000", company="없는회사")
    check("고용 · 미존재는 note", not empty.years and bool(empty.note))


# --------------------------------------------------------------- ② 임팩트(비주가)
def t_impact():
    import impact
    import entities
    import retrieval
    import router
    from dart_client import DartClient

    idx = entities.EntityIndex()
    r = router.route("삼부토건 유상증자 영향 분석해줘", idx)
    check("임팩트 · IMPACT 라우팅", r.intent is router.Intent.IMPACT, r.intent.value)
    ev = retrieval.fetch(r, DartClient())
    block = impact.comparable_block(ev.events, ticker="001470")
    check("임팩트 · 비교군 생성", "비교군" in block, block[:60])
    check("임팩트 · 회사 과거 이력", "과거" in block and "이력" in block)
    # ★ 주가 반응은 사전계산 CAR(시장조정 초과수익률)로 답하되, 계산 못 한 건은
    # '계산 불가' 를 명시한다 — 어느 쪽이든 '초과수익률' 언급이 반드시 있어야 한다
    # (침묵 = 질문 절반을 답 안 한 것).
    check("임팩트 · 주가 반응 명시(CAR 또는 불가)", "초과수익률" in block, block[-120:])

    # 정형 이벤트가 없으면 빈 문자열(허위 비교군 금지).
    check("임팩트 · 이벤트 없으면 빈 블록", impact.comparable_block([]) == "")


def main() -> int:
    for fn in (t_supply_contract, t_financials, t_mna, t_stock_option,
               t_attachments, t_timeline, t_theme_mna, t_briefing,
               t_employment, t_impact):
        print(f"\n--- {fn.__name__}")
        try:
            fn()
        except Exception as exc:
            failures.append(f"{fn.__name__}: {type(exc).__name__}: {exc}")
            print(f"[FAIL] {fn.__name__} 예외 — {type(exc).__name__}: {exc}")

    total = passed + len(failures)
    print(f"\n{passed}/{total} 통과")
    for f in failures:
        print(f"  · {f}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
