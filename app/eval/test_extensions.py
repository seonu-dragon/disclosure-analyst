"""확장기능 회귀 테스트 (#1~#13) + 기획 기능.

## 왜 뒤늦게 만드는가

이 모듈들은 만들 때 **눈으로 한 번 확인하고** 넘어갔다. 그런데 이 프로젝트에서 잡은 결함
15개 이상이 전부 **에러 없이 그럴듯한 답을 내는** 유형이었다. 회귀 테스트가 없으면
그런 결함이 생겨도 아무도 못 잡는다.

실제로 `corrections` 의 대문자 태그 버그가 정확히 이 공백에서 나왔다 — 규칙 파서가
죽은 채로 오래 지났고, 골드셋을 만들고서야 발견됐다.

## 기대값의 출처

**전부 대화 중 원문·API 로 직접 확인한 값**이다. 추측으로 넣은 값은 없다.
정기보고서 기반이라 **연 1~4회만 갱신**되므로 값이 자주 바뀌지 않는다.
다만 새 사업보고서가 나오면 당기 기준이 이동하므로, 그때는 기대값을 갱신해야 한다
(그 갱신 자체가 '데이터가 바뀌었다' 는 신호다).

    py -X utf8 eval/test_extensions.py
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


def approx(a, b, tol=0.05) -> bool:
    if a is None or b is None:
        return False
    return abs(float(a) - float(b)) <= tol


# --------------------------------------------------------------------- #1 조달자금
def t_capital_use():
    import capital_use
    rep = capital_use.build("024850", years=["2025"], company="HLB이노베이션")
    check("#1 조달자금 · 레코드 존재", len(rep.records) > 0, f"{len(rep.records)}건")

    # 계획 '운영자금' → 실제 'Verismo 지분 취득' 이 목적 변경으로 잡혀야 한다.
    changed = [r for r in rep.records if r.purpose_changed]
    check("#1 목적 변경 탐지", any("Verismo" in (r.real_purpose or "") for r in changed),
          f"변경 {len(changed)}건")

    # ★ 오탐 방지 — '운영자금' → 상세 서술은 변경이 아니다(범주 사전).
    rec = capital_use.CapitalUse(corp_name="", kind="사모",
                                 plan_purpose="운영자금",
                                 real_purpose="퇴직연금, ERP개발, 원부자재 매입")
    check("#1 범주 동일 시 변경 아님", rec.purpose_changed is False, str(rec.purpose_changed))

    # 합계 행·빈 행이 레코드로 들어오면 안 된다.
    noisy = [r for r in rep.records if "합계" in (r.real_purpose or "").replace(" ", "")]
    check("#1 합계 행 제외", not noisy, f"{len(noisy)}건 유입")


# --------------------------------------------------------------------- #2 감사의견
def t_audit_opinion():
    import audit_opinion
    p = audit_opinion.build("001470", company="삼부토건")
    cur = p.current
    check("#2 당기 의견 = 의견거절", cur is not None and cur.opinion == "의견거절",
          cur.opinion if cur else "당기 없음")
    check("#2 기수 3개 분리", len(p.records) == 3, f"{len(p.records)}건")

    # ★ 기수 구분 — 과거 비적정을 현재로 보고하면 안 된다.
    m = audit_opinion.build("001080", company="만호제강")
    cur_m = m.current
    check("#2 만호제강 당기는 적정", cur_m is not None and cur_m.opinion == "적정의견",
          cur_m.opinion if cur_m else "당기 없음")
    check("#2 과거 비적정은 '현재 아님' 으로 표기",
          any("현재 상태 아님" in s for s in m.signals), str(m.signals)[:60])

    # 빈 행이 감사인 교체로 오검출되면 안 된다.
    check("#2 감사인 교체 오검출 없음", len(m.auditor_changes) == 0,
          str(m.auditor_changes))


# --------------------------------------------------------------------- #3 부채만기
def t_debt_maturity():
    import debt_maturity
    p = debt_maturity.build("000520", company="삼일제약")
    check("#3 총 미상환 190억", approx(p.total_outstanding / 1e8, 190, 1),
          f"{p.total_outstanding/1e8:.1f}억")
    check("#3 1년 내 만기 150억", approx(p.within_year_total / 1e8, 150, 1),
          f"{p.within_year_total/1e8:.1f}억")

    # ★ 합계 행을 더하면 두 배가 된다.
    check("#3 이중계상 없음", p.total_outstanding < 250e8,
          f"{p.total_outstanding/1e8:.1f}억 — 두 배 계상 의심")

    g = debt_maturity.build("000500", company="가온전선")
    check("#3 1년 내 없음 케이스", g.within_year_total == 0,
          f"{g.within_year_total/1e8:.1f}억")


# --------------------------------------------------------------------- #4 주식총수
def t_share_count():
    import share_count
    p = share_count.build("340360", company="다보링크")
    c = p.common
    check("#4 발행주식 51,012,909주", c is not None and c.outstanding == 51012909,
          str(c.outstanding if c else None))
    check("#4 정관 여력 산출", c is not None and c.headroom_pct is not None
          and c.headroom_pct > 80, f"{c.headroom_pct if c else None}")

    # ★ 감소를 '희석' 이라 부르면 정반대다.
    s = share_count.build("005930", company="삼성전자")
    sig = " ".join(s.signals)
    check("#4 감소 시 '희석' 이라 하지 않음",
          ("희석 아님" in sig) or ("감소" in sig), sig[-70:])


# --------------------------------------------------------------------- #5·6·8 지배구조
def t_governance():
    import governance
    p = governance.build("001470", company="삼부토건")
    check("#5 최대주주 변동 14건", len(p.owner_changes) >= 14, f"{len(p.owner_changes)}건")
    first, last = p.owner_changes[0], p.owner_changes[-1]
    check("#5 지분 32.83% → 3.39%",
          approx(first.stake_pct, 32.83) and approx(last.stake_pct, 3.39),
          f"{first.stake_pct} → {last.stake_pct}")
    check("#8 소액주주 96.61%", approx(p.minority_stake_pct, 96.61, 0.1),
          str(p.minority_stake_pct))

    # ★ 변동 없으면 빈 행 하나가 온다 — 세면 "최대주주가 바뀌었다" 는 정반대 사실.
    s = governance.build("005930", company="삼성전자")
    check("#5 빈 행을 변동으로 세지 않음", len(s.owner_changes) == 0,
          f"{len(s.owner_changes)}건")
    check("#6 보수 5억 이상 존재", len(s.pay) >= 5, f"{len(s.pay)}명")


# --------------------------------------------------------------------- #7 타법인 출자
def t_investments():
    import investments
    p = investments.build("340360", company="다보링크")
    check("#7 출자 1건 (합계 행 제외)", len(p.items) == 1, f"{len(p.items)}건")
    it = p.items[0]
    check("#7 에코비아 지분 100%", it.name.replace(" ", "").endswith("에코비아")
          and approx(it.end_stake_pct, 100), f"{it.name} {it.end_stake_pct}")
    check("#7 장부가 손상 -78.6%", approx(it.impairment_pct, -78.6, 0.5),
          str(it.impairment_pct))
    check("#7 피출자사 적자 탐지", it.investee_distressed, str(it.investee_net_income))


# --------------------------------------------------------------------- #9 리스크
def t_distress():
    import distress
    p = distress.build("001470", company="삼부토건")
    kinds = {e.kind for e in p.events}
    check("#9 회생절차 탐지", "회생절차 개시신청" in kinds, str(kinds))
    check("#9 영업정지 탐지", "영업정지" in kinds, str(kinds))
    check("#9 심각도 3 존재", p.max_severity >= 3, str(p.max_severity))

    h = distress.build("001750", company="한양증권")
    crit = [e for e in h.events if e.critical_suit]
    check("#9 자본조달 관련 소송 플래그", len(crit) >= 1,
          str([e.fields.get("case") for e in h.events]))


# --------------------------------------------------------------------- #10 증권신고서
def t_offerings():
    import offerings
    p = offerings.build("477850", begin="20250101", company="마키나락스")
    check("#10 증권신고서 파싱 (group 구조)", len(p.items) >= 1, f"{len(p.items)}건")
    if p.items:
        o = p.items[0]
        names = " ".join(n for _, n, _ in o.underwriters)
        check("#10 인수인 미래에셋증권", "미래에셋" in names, names[:40])
        check("#10 모집총액 329억", approx((o.total or 0) / 1e8, 329.4, 1),
              f"{(o.total or 0)/1e8:.1f}억")


# --------------------------------------------------------------------- #11·13 배당·자본
def t_dividends():
    import dividends
    p = dividends.build("005930", company="삼성전자")
    payout = p.dividends.get("현금배당성향(%)") or {}
    check("#11 배당성향 당기 25.1%", approx(payout.get("당기"), 25.1, 0.2),
          str(payout.get("당기")))

    # ★ API 회사명이 호출자 값을 이긴다.
    wrong = dividends.build("039830", company="아이오케이이엔엠")
    check("#11 회사명은 API 값 우선", wrong.company == "오로라", wrong.company)

    k = dividends.build("078860")
    check("#13 자본 변동 이력", len(k.changes) >= 20, f"{len(k.changes)}건")


# --------------------------------------------------------------------- #12 동종비교
def t_peer_compare():
    import peer_compare
    peers = peer_compare.peers_from_index("340360")
    check("#12 비교군 확보", len(peers) >= 3, f"{len(peers)}개")
    cmp_ = peer_compare.build("340360", peers)
    check("#12 대상 포함", cmp_.focus is not None, "focus 없음")

    # ★ 계정명이 '당기순이익(손실)' 이라 완전일치로 잡으면 전 종목 미산출된다.
    with_net = [p for p in cmp_.peers if p.net_margin is not None]
    check("#12 순이익률 산출 (접두 매칭)", len(with_net) >= 2,
          f"{len(with_net)}/{len(cmp_.peers)}개사")
    check("#12 회사명 채움", all(p.company for p in cmp_.peers),
          str([p.company for p in cmp_.peers][:3]))


# --------------------------------------------------------------------- 기획 기능
def t_planned_features():
    import briefing
    import earnings_gap
    import ownership
    import timeline
    from datetime import date

    b = briefing.brief(days=7, end=date(2026, 7, 16), min_score=0.35)
    check("① 브리핑 선별", b["브리핑 선별"] > 0, str(b["브리핑 선별"]))
    # ★ 무상증자 희석률을 규모 점수에 넣으면 브리핑 최상단을 차지한다.
    top = b["items"][0] if b["items"] else None
    check("① 무상증자가 최상단이 아님", top is None or top.event_kind != "무상증자",
          top.event_kind if top else "없음")

    t = timeline.build("340360")
    check("③ 타임라인 이벤트", len(t.events) >= 2, f"{len(t.events)}건")
    check("③ 열린 리스크 산출", len(t.open_risks(date(2026, 7, 18))) > 0, "없음")

    o = ownership.build("340360")
    check("S3 지분 이벤트", len(o.events) >= 20, f"{len(o.events)}건")

    g = earnings_gap.analyze("20260504900324", "043710")
    check("S8 잠정-확정 비교 가능", any(i.diff_pct is not None for i in g.items),
          f"기간 {g.period_end}")


def main() -> int:
    for fn in (t_capital_use, t_audit_opinion, t_debt_maturity, t_share_count,
               t_governance, t_investments, t_distress, t_offerings,
               t_dividends, t_peer_compare, t_planned_features):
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
