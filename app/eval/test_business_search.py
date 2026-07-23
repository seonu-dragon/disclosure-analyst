"""사업 개요 검색 회귀 테스트.

## 이 기능이 지켜야 하는 것

1. **질의어 추출** — "D랩 회사 리스트 알려줘" → "D랩"
2. **본업이 상위에 온다** — 단순 언급 1회짜리가 본업 회사를 이기면 안 된다
3. **근거를 돌려준다** — 스니펫 없이 목록만 주면 신뢰할 수 없다
4. **회사 특정을 요구하지 않는다** — 이 질의는 회사가 아니라 **회사군**을 찾는다
5. **없으면 없다고 한다** — 억지로 채우지 않는다

4번이 특히 중요하다. 파이프라인이 "모든 질의는 회사를 특정한다" 를 암묵적으로 전제하고
있어서, 연결할 때 **두 군데**(라우터·fetch_extension)에서 막혔다.

    py -X utf8 eval/test_business_search.py
"""

from __future__ import annotations

import sys
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import business_index as bi  # noqa: E402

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


def main() -> int:
    import entities
    import render
    import router as R

    cov = bi.coverage()
    check("인덱스 수록량", cov["수록 법인"] >= 2000, f"{cov['수록 법인']}개")

    # --- 1) 질의어 추출
    cases = [
        ("D랩 회사 리스트 알려줘", "D랩"),
        ("위성 만드는 회사", "위성"),
        ("리츠 하는 회사 목록", "리츠"),
        ("전고체 배터리 관련 기업 알려줘", "전고체 배터리"),
    ]
    for q, want in cases:
        got = bi.query_term(q)
        check(f"질의어 추출 {q[:18]!r}", got == want, f"{got!r} != {want!r}")

    # --- 2) 동의어 확장
    terms = bi.expand_terms("리츠")
    check("동의어 확장 (리츠→부동산투자회사)", "부동산투자회사" in terms, str(terms))

    # --- 3) 본업이 상위에 온다
    hits = bi.search("위성", limit=10)
    check("위성 검색 결과 존재", len(hits) >= 3, f"{len(hits)}건")
    if hits:
        top = hits[0]
        # 본업 회사는 개요에 여러 번 등장하므로 적합도가 확연히 높아야 한다.
        check("본업이 최상위 (적합도 격차)",
              top.score >= 5.0, f"1위 {top.company} {top.score}")
        # 단순 언급 1회짜리가 최상위를 차지하면 정규화가 깨진 것이다.
        check("스니펫(근거) 포함", len(top.snippets) >= 1, "스니펫 없음")
        check("근거 링크", top.rcept_no != "", "rcept_no 없음")

    # --- 4) 리츠 검색 — 동의어가 실제로 먹는지
    r = bi.search("리츠", limit=10)
    check("리츠 검색 결과", len(r) >= 3, f"{len(r)}건")
    if r:
        matched = set()
        for h in r[:5]:
            matched.update(h.matched_terms)
        check("동의어 매칭 작동", "부동산투자회사" in matched or "리츠" in matched,
              str(matched))

    # --- 4-1) ★ 표기 갈림 — 같은 것을 물으면 같은 답이 나와야 한다.
    #     사전 없이는 'D램' 4건 / 'DRAM' 4건이었고 겹치는 회사가 1곳뿐이었다.
    sets = {}
    for q in ("D램", "DRAM", "디램"):
        sets[q] = {h.company for h in bi.search(q, limit=6)}
    check("D램/DRAM 결과 일치", sets["D램"] == sets["DRAM"],
          f"D램 {sorted(sets['D램'])[:3]} vs DRAM {sorted(sets['DRAM'])[:3]}")
    check("표기 변형 간 교집합", len(sets["D램"] & sets["디램"]) >= 3,
          f"교집합 {len(sets['D램'] & sets['디램'])}개")

    # --- 4-2) ★ 상위어보다 소재명이 흔한 테마
    #     '전력반도체'(16개사) < SiC(87)·GaN(116). 상위어만 사전에 두면 대부분을 놓친다.
    pw = bi.search("전력반도체", limit=30)
    check("전력반도체 검색 결과", len(pw) >= 10, f"{len(pw)}건")
    by_material = [h for h in pw
                   if any(t in ("SiC", "GaN", "실리콘카바이드", "질화갈륨")
                          for t in h.matched_terms)]
    check("소재명(SiC/GaN)으로 확장 매칭", len(by_material) >= 10,
          f"{len(by_material)}/{len(pw)}건")

    # 실측 기반으로 넣은 그룹들이 실제로 결과를 내는지
    for theme, least in (("HBM", 3), ("원전", 3), ("수소", 3), ("비만치료제", 3)):
        n = len(bi.search(theme, limit=10))
        check(f"테마 '{theme}' 검색", n >= least, f"{n}건")

    # --- 4-3) 업종코드
    conn0 = bi.connect()
    filled = conn0.execute(
        "SELECT COUNT(*) c FROM business WHERE induty!=''").fetchone()["c"]
    check("업종코드 수집", filled >= 2000, f"{filled}개사")
    check("업종 자릿수 정규화", bi.industry_major("29271") == "29"
          and bi.industry_major("292") == "29",
          "3~5자리 혼재를 흡수하지 못함")
    check("업종 인식", bi.detect_industry("반도체 업종 중 HBM") == "26"
          and bi.detect_industry("그냥 HBM") is None, "detect_industry 오작동")
    check("업종 표현이 검색어에서 제거됨",
          bi.query_term("반도체 업종 중 HBM 하는 회사") == "HBM",
          bi.query_term("반도체 업종 중 HBM 하는 회사"))

    # ★ 업종 필터는 기본이 아니어야 한다 — KSIC 상 반도체 장비는 '기타 기계·장비'(29)라
    #    '반도체 업종'(26)으로 거르면 가장 관련 깊은 회사들이 빠진다.
    all_hbm = bi.search("HBM", limit=30)
    eq_only = bi.search("HBM", limit=30, industry="26")
    check("업종 필터 미적용이 더 넓음", len(all_hbm) > len(eq_only),
          f"전체 {len(all_hbm)} vs 26만 {len(eq_only)}")
    majors = {h.induty[:2] for h in all_hbm if h.induty}
    check("HBM 테마가 여러 업종에 걸침", len(majors) >= 3, str(majors))

    o3 = render.answer("반도체 업종 중 HBM 하는 회사")
    check("업종 필터 시 배제 경고", "제외" in o3["answer"], o3["answer"][:80])

    # --- 5) 없는 것은 없다고 한다
    none_hits = bi.search("존재하지않는사업분야xyz", limit=5)
    check("없는 검색어 → 0건", len(none_hits) == 0, f"{len(none_hits)}건")

    # --- 6) 파이프라인 연결 (회사 특정을 요구하지 않는다)
    idx = entities.EntityIndex()
    route = R.route("위성 만드는 회사 리스트 알려줘", idx)
    check("라우팅 = 사업검색", route.intent is R.Intent.BUSINESS, route.intent.value)
    check("회사 없어도 되묻지 않음", route.clarify is None, str(route.clarify)[:50])

    out = render.answer("위성 만드는 회사 리스트 알려줘")
    check("응답 생성", "위성" in out["answer"], out["answer"][:50])
    check("인용 포함", len(out["citations"]) >= 3, f"{len(out['citations'])}건")

    # --- 7) 개요 추출 — 목차가 아니라 본문
    conn = bi.connect()
    row = conn.execute(
        "SELECT overview FROM business WHERE company='BYC'").fetchone()
    if row:
        # 목차를 집으면 '상장(또는 등록ㆍ지정)' 같은 안내가 앞에 온다.
        check("개요가 목차가 아닌 본문", "사업" in row["overview"][:60],
              row["overview"][:60])

    # --- 8) 테마 × 공시 교차 스크리닝
    import theme_screen
    res = theme_screen.screen("D램", api="cvbdIsDecsn", event_label="전환사채 발행")
    check("교차: 테마 풀 확보", res.pool_size >= 30, f"{res.pool_size}개사")
    check("교차: 공시 이력 매칭", len(res.hits) >= 3, f"{len(res.hits)}개사")
    check("교차: 이벤트 근거 포함",
          all(h.events and h.events[0].get("rcept_no") for h in res.hits),
          "rcept_no 없는 히트 존재")

    # ★ 정밀도 — 추이 확장이 '반도체' 까지 번져 무관한 바이오 회사가 1위로 온 적이 있다.
    names = [h.company for h in res.hits]
    check("교차: 무관 종목 배제", "에이프로젠바이오로직스" not in names,
          f"상위 {names[:3]}")

    r2 = R.route("D램 하는 회사 중 리픽싱 CB 발행한 곳", idx)
    check("교차: 라우팅 = 테마스크리닝", r2.intent is R.Intent.THEME_SCREEN,
          r2.intent.value)
    o2 = render.answer("D램 하는 회사 중 리픽싱 CB 발행한 곳")
    check("교차: 응답 + 인용", "관련" in o2["answer"] and len(o2["citations"]) >= 3,
          f"인용 {len(o2['citations'])}건")

    # --- 관계 판별(생산 주체) — "생산하는 회사" 질의에서 장비·소재사가 생산 주체로
    #     섞이지 않게 하는 규칙 1단. 실측 오탐 사례를 합성문으로 고정한다.
    rel_cases = [
        ("당사는 DRAM, NAND Flash 등의 제품을 생산 · 판매하고 있습니다.", "production"),
        ("당사의 주력 제품은 D램 모듈이며 서버 시장에 공급합니다.", "production"),
        ("연결회사는 메모리 개발에 집중하여 디램(DRAM)을 순차적으로 개발 및 판매하였습니다.",
         "production"),                                    # 팹리스(제주반도체형)
        ("고객사의 D램 생산라인 증설에 따라 당사 장비 수주가 증가하였습니다.", "supply"),
        ("(DRAM, NAND)를 생산하는 과정에서의 소재로 사용되고 있습니다.", "supply"),
        ("D램 생산업체들의 투자 확대가 당사 실적에 긍정적입니다.", "mention"),
        ("DRAM 및 NAND 모두 수요 증가율과 생산 증가율이 유사하게 움직이며", "mention"),
        ("메모리 반도체 산업이 DRAM 제품을 대량 생산하는 것과 달리", "mention"),
        ("시스템반도체는 메모리반도체에 비해 다품종 소량생산이며", "mention"),
    ]
    terms = ["D램", "DRAM", "디램", "메모리반도체"]
    for text, want in rel_cases:
        got, _ = bi.relation_for(text, terms)
        check(f"관계판별: {want} — {text[:22]}", got == want, f"got={got}")
    check("관계판별: 생산 질의 감지", bi.is_production_query("D램을 생산하는 회사들")
          and not bi.is_production_query("D램 관련 회사"), "")

    total = passed + len(failures)
    print(f"\n{passed}/{total} 통과")
    for f in failures:
        print(f"  · {f}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
