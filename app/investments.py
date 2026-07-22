"""확장기능 #7 — 타법인 출자현황 (기획서 S4 '그룹·자회사 단절' 의 해법).

## 왜 S4 의 답인가

기획서 S4: **비상장 자회사의 공시가 모회사 주가에 영향을 주는데 DART 는 회사 단위 검색만
된다.** 자회사를 알아내려면 사업보고서를 열어 계열사 현황을 읽어야 했다.

`otrCprInvstmntSttus` 가 그걸 정형으로 준다 — 출자 대상 법인명, 지분율, 장부가액,
그리고 **피출자사의 최근 총자산·당기순손익**까지.

## 여기서 나오는 신호

1. **장부가 손상** — 최초취득금액 대비 기말 장부가액이 크게 낮으면 손상차손이 반영된 것이다.
   실측(다보링크→에코비아): 최초취득 5.0억 → 기말 장부가 1.07억 (**-78.6%**)
2. **부실 피출자사** — `recent_bsns_year_fnnr_sttus_thstrm_ntpf`(당기순손익)가 적자이고
   총자산이 작으면 추가 출자·손상 위험. 위 사례는 순손실 -3.95억 / 총자산 2.25억
3. **출자 집중도** — 특정 법인에 출자가 몰리면 그 회사의 실적이 곧 모회사 실적이다
4. **신규 출자** — `frst_acqs_de` 가 최근이면 자금 사용처 추적(#1)과 이어진다

## ⚠️ '합계' 행

`inv_prm='합계'` 행이 섞여 온다. 출자 대상 하나로 세면 **건수와 금액이 모두 두 배**가 된다.
(출자처가 하나뿐인 회사는 합계 행이 그 값을 그대로 복제하므로 특히 티가 안 난다.)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from dart_client import DartClient

REPRT_ANNUAL = "11011"
IMPAIRMENT_THRESHOLD = 0.3      # 장부가가 최초취득의 70% 미만이면 손상으로 본다


def _num(v):
    t = str(v if v is not None else "").replace(",", "").strip()
    if not t or t == "-":
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _text(v):
    t = str(v if v is not None else "").strip()
    return "" if t == "-" else t


@dataclass
class Investment:
    name: str
    purpose: str = ""
    first_date: str = ""
    first_amount: float | None = None
    end_shares: float | None = None
    end_stake_pct: float | None = None
    end_book_value: float | None = None
    change_amount: float | None = None
    valuation_pl: float | None = None
    investee_assets: float | None = None
    investee_net_income: float | None = None

    @property
    def impairment_pct(self) -> float | None:
        """최초취득 대비 기말 장부가 하락률. 손상차손의 대용 지표."""
        if not self.first_amount or self.end_book_value is None:
            return None
        return (self.end_book_value - self.first_amount) / self.first_amount * 100

    @property
    def investee_distressed(self) -> bool:
        return (self.investee_net_income is not None
                and self.investee_net_income < 0)

    @property
    def signals(self) -> list[str]:
        out: list[str] = []
        imp = self.impairment_pct
        if imp is not None and imp <= -IMPAIRMENT_THRESHOLD * 100:
            out.append(f"장부가 하락 {imp:+.1f}% "
                       f"(최초취득 {self.first_amount/1e8:,.2f}억 → "
                       f"기말 {self.end_book_value/1e8:,.2f}억) — 손상 가능성")
        if self.investee_distressed:
            s = f"피출자사 당기순손실 {self.investee_net_income/1e8:,.2f}억"
            if self.investee_assets:
                s += f" (총자산 {self.investee_assets/1e8:,.2f}억)"
                if abs(self.investee_net_income) > self.investee_assets:
                    s += " — 순손실이 총자산을 초과"
            out.append(s)
        if self.valuation_pl is not None and self.valuation_pl < 0:
            out.append(f"평가손실 {self.valuation_pl/1e8:,.2f}억")
        return out

    def line(self) -> str:
        bits = [self.name]
        if self.end_stake_pct is not None:
            bits.append(f"지분 {self.end_stake_pct:g}%")
        if self.end_book_value is not None:
            bits.append(f"장부가 {self.end_book_value/1e8:,.2f}억")
        if self.purpose:
            bits.append(self.purpose)
        head = " · ".join(bits)
        if self.first_date:
            head += f"  (최초취득 {self.first_date})"
        return head


@dataclass
class InvestmentProfile:
    ticker: str
    company: str = ""
    year: str = ""
    items: list[Investment] = field(default_factory=list)
    note: str = ""
    # 근거 접수번호. 정기보고서 응답의 rcept_no 를 모아 인용으로 내보낸다.
    rcept_nos: list[str] = field(default_factory=list)

    @property
    def total_book_value(self) -> float:
        return sum(i.end_book_value or 0 for i in self.items)

    @property
    def flagged(self) -> list[Investment]:
        return [i for i in self.items if i.signals]

    @property
    def subsidiaries(self) -> list[Investment]:
        """지분 50% 초과 = 사실상 자회사. S4 의 '그룹 뷰' 출발점."""
        return [i for i in self.items
                if i.end_stake_pct is not None and i.end_stake_pct > 50]

    @property
    def signals(self) -> list[str]:
        out: list[str] = []
        if self.items:
            out.append(f"출자 {len(self.items)}건 · 장부가 합계 "
                       f"{self.total_book_value/1e8:,.1f}억")
        subs = self.subsidiaries
        if subs:
            out.append(f"지분 50% 초과 {len(subs)}건: "
                       + ", ".join(f"{s.name}({s.end_stake_pct:g}%)" for s in subs[:6]))
        distressed = [i for i in self.items if i.investee_distressed]
        if distressed:
            total_loss = sum(i.investee_net_income or 0 for i in distressed)
            out.append(f"적자 피출자사 {len(distressed)}건 · 손실 합계 "
                       f"{total_loss/1e8:,.1f}억")
        return out

    def render(self, limit: int = 15) -> str:
        lines = [f"[타법인 출자] {self.company}({self.ticker}) · {self.year}년 사업보고서 기준"]
        if self.note:
            lines.append(f"  ※ {self.note}")
        for i in self.items[:limit]:
            lines.append(f"  {i.line()}")
            for s in i.signals:
                lines.append(f"      ▶ {s}")
        if len(self.items) > limit:
            lines.append(f"  … 외 {len(self.items) - limit}건")
        for s in self.signals:
            lines.append(f"  ▶ {s}")
        if self.items:
            lines.append("")
            lines.append("※ 장부가 하락은 손상차손 외에 지분 일부 처분으로도 발생합니다. "
                         "피출자사 재무는 '최근 사업연도' 기준이라 시점이 다를 수 있습니다.")
        return "\n".join(lines)


def build(ticker: str, *, year: str | None = None,
          client: DartClient | None = None, company: str = "") -> InvestmentProfile:
    client = client or DartClient()
    year = year or str(date.today().year - 1)
    prof = InvestmentProfile(ticker=ticker.zfill(6), company=company, year=year)

    corp_code = client.corp_map().get(ticker.zfill(6), "")
    if not corp_code:
        prof.note = "DART 법인코드를 찾지 못했습니다."
        return prof

    data = client.get("otrCprInvstmntSttus.json",
                      {"corp_code": corp_code, "bsns_year": year,
                       "reprt_code": REPRT_ANNUAL})
    if str(data.get("status")) != "000":
        prof.note = f"타법인 출자현황 조회 결과 없음 (status={data.get('status')})"
        return prof

    for row in data.get("list") or []:
        prof.company = prof.company or _text(row.get("corp_name"))
        rc = str(row.get("rcept_no") or "").strip()
        if rc and rc not in prof.rcept_nos:
            prof.rcept_nos.append(rc)
        name = _text(row.get("inv_prm"))
        # ⚠️ 합계 행. 출자처가 하나뿐이면 값이 그대로 복제돼 티가 안 난다.
        if not name or name.replace(" ", "") in ("합계", "계", "소계"):
            continue
        prof.items.append(Investment(
            name=name,
            purpose=_text(row.get("invstmnt_purps")),
            first_date=_text(row.get("frst_acqs_de")),
            first_amount=_num(row.get("frst_acqs_amount")),
            end_shares=_num(row.get("trmend_blce_qy")),
            end_stake_pct=_num(row.get("trmend_blce_qota_rt")),
            end_book_value=_num(row.get("trmend_blce_acntbk_amount")),
            change_amount=_num(row.get("incrs_dcrs_acqs_dsps_amount")),
            valuation_pl=_num(row.get("incrs_dcrs_evl_lstmn")),
            investee_assets=_num(row.get("recent_bsns_year_fnnr_sttus_tot_assets")),
            investee_net_income=_num(row.get("recent_bsns_year_fnnr_sttus_thstrm_ntpf")),
        ))

    prof.items.sort(key=lambda i: i.end_book_value or 0, reverse=True)
    if not prof.items:
        prof.note = f"{year}년 사업보고서에 타법인 출자 기재가 없습니다."
    return prof


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "340360"
    print(build(tk).render())
