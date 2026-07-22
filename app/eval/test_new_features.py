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


def main() -> int:
    for fn in (t_supply_contract, t_financials, t_mna):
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
