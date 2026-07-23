"""회귀 테스트 — 애널리스트 확장(통합 뷰·CAR·급변원인·레드플래그·내부자·비교·크로스섹션 CAR).

원칙은 기존 테스트와 같다: **에러 없이 그럴듯한 답을 내는** 결함을 잡는다. 인덱스만 쓰는
결정적 경로(크로스섹션 CAR·벤치마크·급변원인 로직)는 값·구조를 정밀 검증하고, 라이브
DART/시세가 필요한 경로(레드플래그·내부자·비교·통합뷰)는 **구조·부호·안전 속성**만 고정한다.

    py -X utf8 eval/test_analyst.py
"""

from __future__ import annotations

import sys
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")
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


# ------------------------------------------------- 결정적: CAR 인덱스(네트워크 불필요)
def t_car_index():
    import car_index
    import index_store
    conn = index_store.connect()

    dist = car_index.distribution(conn, "piicDecsn")          # 유상증자
    check("CAR · 유상증자 분포 산출", bool(dist) and dist["n"] > 20,
          f"{dist}")
    check("CAR · 분포 키 완비",
          all(k in dist for k in ("mean", "median", "neg", "p25", "p75")), f"{dist}")

    bench = car_index.benchmark(conn, "cvbdIsDecsn")           # 전환사채
    check("CAR · 전환사채 벤치마크 전수집계", bool(bench) and bench["n"] > 20,
          f"{bench}")

    # 리픽싱 필터가 표본을 실제로 좁히는가(없는 것 < 전체)
    refix_no = car_index.distribution(conn, "cvbdIsDecsn", has_refix=0)
    allcb = car_index.distribution(conn, "cvbdIsDecsn")
    if refix_no and allcb:
        check("CAR · 리픽싱 필터가 표본을 좁힘", refix_no["n"] <= allcb["n"],
              f"{refix_no['n']} vs {allcb['n']}")


# ------------------------------------------------- 결정적: 크로스섹션 CAR(인덱스 경로)
def t_cross_section_car():
    import render
    out = render.answer("유상증자 공시 후 시장 평균 주가 반응은?")
    ans = out["answer"]
    check("크로스섹션 CAR · noRecords 아님", out["noRecords"] is False, ans[:60])
    check("크로스섹션 CAR · 반응 통계 포함", "주가반응" in ans and "평균" in ans, ans[:80])
    # 회사 특정 없이 성립(되묻지 않는다)
    check("크로스섹션 CAR · 되묻지 않음", out["clarifying"] is False)


# ------------------------------------------------- 결정적: 급변원인 로직(합성 데이터)
def t_movers_logic():
    import overview
    b = overview.Brief(ticker="000000", name="테스트")
    # 하루 -25% 급락 + 그날 유상증자 공시
    b.chart = [{"d": "2026-06-01", "c": 1000}, {"d": "2026-06-02", "c": 1000},
               {"d": "2026-06-03", "c": 750},  {"d": "2026-06-04", "c": 760},
               {"d": "2026-06-05", "c": 755}]
    b.disclosures = [{"kind": "유상증자", "date": "2026-06-03", "rcept": "20260603000001",
                      "line": "제3자배정"}]
    movers = overview._movers(b, {})
    hit = next((m for m in movers if m["d"] == "2026-06-03"), None)
    check("급변원인 · -25% 급락 탐지", hit is not None and hit["retPct"] < -20,
          f"{[m['d'] for m in movers]}")
    check("급변원인 · 그날 공시를 원인으로 태깅",
          bool(hit) and hit.get("cause") and hit["cause"]["type"] == "공시",
          f"{hit}")
    # 원인 없는 급변은 '미상'(억지 태깅 금지) — 차트 3포인트 이상 필요
    b2 = overview.Brief(ticker="000001", name="무공시")
    b2.chart = [{"d": "2026-06-01", "c": 1000}, {"d": "2026-06-02", "c": 1000},
                {"d": "2026-06-03", "c": 700}]
    m2 = overview._movers(b2, {})
    check("급변원인 · 원인 없으면 미상", bool(m2) and m2[0]["cause"] is None, f"{m2}")

    # 시장보정 — 그날 지수도 크게 빠졌으면 개별 공시 탓이 아니라 '시장 동반'
    b3 = overview.Brief(ticker="000002", name="시장동반")
    b3.chart = [{"d": "2026-06-01", "c": 1000}, {"d": "2026-06-02", "c": 1000},
                {"d": "2026-06-03", "c": 920}]     # -8%
    b3.disclosures = [{"kind": "유상증자", "date": "2026-06-03", "rcept": "x", "line": ""}]
    m3 = overview._movers(b3, {}, market={"2026-06-03": -0.075})   # 지수 -7.5%
    check("급변원인 · 시장 급락일은 '시장 동반'으로",
          bool(m3) and m3[0]["cause"] and m3[0]["cause"]["type"] == "시장", f"{m3}")


# ------------------------------------------------- 라이브: 레드플래그(구조·안전)
def t_redflags():
    import redflags
    dp = redflags.build("001470", "삼부토건")          # 부실 사례
    titles = " ".join(f.title for f in dp.flags)
    check("레드플래그 · 부실기업 심각 플래그 존재",
          any(f.sev == "high" for f in dp.flags), f"{len(dp.flags)}건")
    check("레드플래그 · 감사의견/회생 포착",
          ("감사의견" in titles or "회생" in titles or "부도" in titles), titles[:80])
    # 정상 기업은 억지 플래그를 만들지 않는다
    clean = redflags.build("005930", "삼성전자")
    check("레드플래그 · 정상기업 심각 플래그 없음",
          not any(f.sev == "high" for f in clean.flags),
          f"{[f.title for f in clean.flags]}")


# ------------------------------------------------- 라이브: 내부자(인물별 집계·부호)
def t_insider():
    import insider
    prof = insider.build("005930", "삼성전자")
    check("내부자 · 매매 보고 존재", len(prof.trades) > 0, f"{len(prof.trades)}건")
    check("내부자 · 인물별로 접힘(raw보다 적다)",
          0 < len(prof.persons) <= len(prof.trades),
          f"인물 {len(prof.persons)} / 보고 {len(prof.trades)}")
    # 순증감 = 인물별 순증감 합과 일치(집계 무결성)
    psum = sum(p["net"] for p in prof.persons)
    check("내부자 · 인물합 = 총순증감", abs(psum - prof.net) < 1, f"{psum} vs {prof.net}")


# ------------------------------------------------- 라이브: 비교 그리드(구조)
def t_compare():
    import compare
    out = compare.build([("005930", "삼성전자"), ("001470", "삼부토건")])
    check("비교 · 그리드 행 수", len(out["rows"]) == 2, f"{len(out['rows'])}")
    check("비교 · 컬럼 완비", set(out["rows"][0]) >=
          {"name", "ticker", "market", "last", "changePct", "capRaises",
           "cumDilution", "meanCar", "opinion"}, str(list(out["rows"][0])))
    # 삼부토건은 감사의견·희석이 삼성과 대비돼야(부실 신호가 드러난다)
    sb = next(r for r in out["rows"] if r["ticker"] == "001470")
    check("비교 · 부실기업 신호 노출(희석 or 비적정)",
          (sb["cumDilution"] or 0) > 50 or (sb["opinion"] and "적정" not in sb["opinion"]),
          f"희석 {sb['cumDilution']} · 의견 {sb['opinion']}")


# ------------------------------------------------- 라이브: 통합 뷰 + IMPACT 브리프
def t_overview_and_impact():
    import render
    out = render.answer("다보링크")
    b = out.get("brief")
    check("통합뷰 · brief 존재", bool(b) and b.get("type") == "overview")
    check("통합뷰 · 가격·차트 존재", bool(b) and b["header"].get("last") and len(b["chart"]) > 10,
          f"chart={len(b['chart']) if b else 0}")
    check("통합뷰 · 이벤트반응 CAR 존재",
          bool(b) and len(b["impact"].get("events", [])) > 0)
    # 방법론 3종이 응답에 명시돼야(방법론 점수): 시장조정·D+1·혼재
    check("통합뷰 · 방법론 명시(시장조정·D+1·혼재)",
          all(k in out["answer"] for k in ("시장조정", "D+1", "혼재")),
          out["answer"][-160:])

    # IMPACT 단독 — 회사 이력 있으면 실제 CAR 브리프, 부재는 noRecords 유지
    imp = render.answer("다보링크가 CB 발행했을 때 주가 어떻게 반응했어?")
    check("IMPACT · 이력 있으면 브리프", bool(imp.get("brief")), imp["answer"][:50])
    absent = render.answer("삼성전자가 전환사채를 발행했을 당시의 주가 변화를 설명해줘")
    check("IMPACT · 부재는 noRecords 유지(하네스 보호)",
          absent["noRecords"] is True and not absent.get("brief"), absent["answer"][:50])


# ------------------------------------------------- 라우팅 견고성(영문 별칭·비교 폴백)
def t_routing_robustness():
    import entities
    import router as R
    idx = entities.EntityIndex()

    # 영문 회사명이 해소돼야 한다(되묻지 않음)
    rt = R.route("Samsung Electronics 분석해줘", idx)
    check("견고성 · 영문 회사명 해소",
          bool(rt.company and rt.company.resolved and rt.company.resolved.ticker == "005930"),
          rt.summary())

    # 2개면 COMPARE, 1개면 PEER 로 폴백(억지 되묻기 금지)
    two = R.route("삼성전자 SK하이닉스 비교", idx)
    check("견고성 · 2개 비교 → COMPARE", two.intent is R.Intent.COMPARE and len(two.companies) >= 2,
          two.summary())
    one = R.route("삼성전자 동종 비교", idx)
    check("견고성 · 1개 비교 → PEER 폴백", one.intent is R.Intent.PEER, one.summary())

    # 종목코드 직접 입력도 해소
    tk = R.route("005930 종합", idx)
    check("견고성 · 종목코드 직접 해소",
          bool(tk.company and tk.company.resolved), tk.summary())


# ------------------------------------------------- 결정적: CAR 유의성(t검정)
def t_car_significance():
    import car_index
    import index_store
    d = car_index.distribution(index_store.connect(), "piicDecsn")
    check("CAR · 유의성 필드(t·sig)",
          "t" in d and "sig" in d and isinstance(d["sig"], bool), f"{d.get('t')},{d.get('sig')}")


if __name__ == "__main__":
    for fn in (t_car_index, t_cross_section_car, t_movers_logic, t_redflags,
               t_insider, t_compare, t_overview_and_impact,
               t_routing_robustness, t_car_significance):
        try:
            fn()
        except Exception as exc:
            import traceback
            traceback.print_exc()
            failures.append(f"{fn.__name__}: {type(exc).__name__}: {exc}")

    print(f"\n{passed}/{passed + len(failures)} 통과")
    if failures:
        print("\n실패:")
        for f in failures:
            print("  -", f)
        sys.exit(1)
