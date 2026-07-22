"""확장기능 #9 — 소송·부도·영업정지·회생절차 등 생존 리스크 이벤트.

기획서가 "이벤트 체인에 넣자" 던 **소송**이 여기 있고, 그보다 무거운 사건들도 함께 있다.
전부 주요사항보고서 계열이라 DS005 와 같은 방식으로 조회된다(기간 파라미터 사용).

    lwstLg               소송 등의 제기
    dfOcr                부도 발생
    bsnSp                영업정지
    ctrcvsBgrq           회생절차 개시신청
    dsRsOcr              해산사유 발생
    bnkMngtPcbg          채권은행 등의 관리절차 개시
    astInhtrfEtcPtbkOpt  자산양수도(기타)·풋백옵션

## 왜 따로 세는가

앞의 확장기능들은 대부분 **정기보고서**라 연 1~4회만 갱신된다. 이 계열은 **수시공시**라
발생 즉시 뜬다. 커버리지 브리핑(①)에 실시간으로 얹을 수 있는 몇 안 되는 확장이다.

## 모듈이 모이면 이야기가 된다 (실측)

    삼부토건: 회생절차 개시신청(2025-02-24, 서울회생법원)
              + 영업정지(중대재해)
              + 감사의견 '의견거절'(#2)
              + 최대주주 지분 32.83% → 3.39%(#5)

    한양증권: 유상증자 결정 → **신주발행금지가처분** 피소(#9)
              → 정정공시(규제기관 요구)(#4)

각 항목은 따로 보면 하나의 사실이지만, 이어 보면 하나의 사건이다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from dart_client import DartClient

# (API, 라벨, 심각도, 필드 매핑)
#   심각도 3 = 존속 위협 / 2 = 영업·재무 타격 / 1 = 사안별 판단
EVENT_SPECS = [
    ("ctrcvsBgrq", "회생절차 개시신청", 3,
     {"date": "rqd", "court": "cpct", "reason": "rq_rs", "plan": "ft_ctp_sc",
      "who": "apcnt"}),
    ("dfOcr", "부도 발생", 3,
     {"date": "df_de", "reason": "df_rs", "plan": "ft_ctp", "amount": "df_amt"}),
    ("dsRsOcr", "해산사유 발생", 3,
     {"date": "ds_rs_de", "reason": "ds_rs", "plan": "ft_ctp"}),
    ("bnkMngtPcbg", "채권은행 관리절차 개시", 2,
     {"date": "bnk_mngt_pcbg_de", "reason": "bnk_mngt_pcbg_rs", "plan": "ft_ctp"}),
    ("bsnSp", "영업정지", 2,
     {"date": "bsnspd", "reason": "bsnsp_rs", "effect": "bsnsp_af", "plan": "ft_ctp"}),
    ("lwstLg", "소송 제기", 1,
     {"date": "lgd", "court": "cpct", "case": "icnm", "who": "ac_ap",
      "claim": "rq_cn", "plan": "ft_ctp"}),
    ("astInhtrfEtcPtbkOpt", "자산양수도·풋백옵션", 1,
     {"date": "ast_inhtrf_de", "reason": "ast_inhtrf_rs"}),
]

# 소송 중에서도 자본조달·경영권에 직접 걸리는 것들은 따로 본다.
CRITICAL_SUIT_KEYWORDS = (
    "신주발행금지", "의결권", "주주총회", "직무집행정지", "회계장부열람",
    "가처분", "무효확인", "취소", "손해배상",
)


def _text(v) -> str:
    t = " ".join(str(v if v is not None else "").split()).strip()
    return "" if t == "-" else t


def _kdate(v) -> str:
    d = "".join(ch for ch in str(v or "") if ch.isdigit())
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) >= 8 else _text(v)


@dataclass
class DistressEvent:
    kind: str
    severity: int
    rcept_no: str
    date: str = ""
    fields: dict[str, str] = field(default_factory=dict)

    @property
    def url(self) -> str:
        return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={self.rcept_no}"

    @property
    def critical_suit(self) -> bool:
        if self.kind != "소송 제기":
            return False
        blob = f"{self.fields.get('case','')} {self.fields.get('claim','')}"
        return any(k in blob for k in CRITICAL_SUIT_KEYWORDS)

    def line(self) -> str:
        mark = "★ " if self.severity >= 3 or self.critical_suit else ""
        head = f"{mark}{self.date or '?'}  [{self.kind}]"
        for key, label in (("case", "사건"), ("who", "상대·신청인"),
                           ("court", "관할"), ("reason", "사유"),
                           ("amount", "금액"), ("effect", "영향")):
            v = self.fields.get(key)
            if v:
                head += f"\n        {label}: {v[:100]}"
        return head


@dataclass
class DistressProfile:
    ticker: str
    company: str = ""
    period: tuple[str, str] = ("", "")
    events: list[DistressEvent] = field(default_factory=list)
    note: str = ""

    @property
    def max_severity(self) -> int:
        return max((e.severity for e in self.events), default=0)

    @property
    def signals(self) -> list[str]:
        out: list[str] = []
        if not self.events:
            return out

        by_kind: dict[str, int] = {}
        for e in self.events:
            by_kind[e.kind] = by_kind.get(e.kind, 0) + 1
        out.append("발생 이벤트: " + ", ".join(f"{k} {v}건" for k, v in by_kind.items()))

        sev3 = [e for e in self.events if e.severity >= 3]
        if sev3:
            out.append("★ 존속 관련 사건 발생: "
                       + ", ".join(f"{e.kind}({e.date})" for e in sev3))
        crit = [e for e in self.events if e.critical_suit]
        if crit:
            out.append("★ 자본조달·경영권 관련 소송: "
                       + ", ".join(f"{e.fields.get('case','소송')}({e.date})" for e in crit[:4]))
        if len(self.events) >= 5:
            out.append(f"조회 기간 내 리스크 이벤트 {len(self.events)}건 — 빈발")
        return out

    def render(self, limit: int = 12) -> str:
        lines = [f"[리스크 이벤트] {self.company}({self.ticker}) · "
                 f"{self.period[0]}~{self.period[1]}"]
        if self.note:
            lines.append(f"  ※ {self.note}")
        if not self.events:
            lines.append("  해당 기간 소송·부도·영업정지·회생 등 리스크 공시가 없습니다.")
            return "\n".join(lines)
        for e in sorted(self.events, key=lambda x: (-x.severity, x.date), reverse=False)[:limit]:
            lines.append(f"  {e.line()}")
            lines.append(f"        {e.url}")
        for s in self.signals:
            lines.append(f"  ▶ {s}")
        return "\n".join(lines)


def build(ticker: str, *, begin: str = "20230101", end: str | None = None,
          client: DartClient | None = None, company: str = "") -> DistressProfile:
    client = client or DartClient()
    end = end or date.today().strftime("%Y%m%d")
    prof = DistressProfile(ticker=ticker.zfill(6), company=company,
                           period=(begin, end))

    corp_code = client.corp_map().get(ticker.zfill(6), "")
    if not corp_code:
        prof.note = "DART 법인코드를 찾지 못했습니다."
        return prof

    for api, label, severity, mapping in EVENT_SPECS:
        try:
            data = client.get(f"{api}.json", {"corp_code": corp_code,
                                              "bgn_de": begin, "end_de": end})
        except Exception:
            continue
        if str(data.get("status")) != "000":
            continue
        for row in data.get("list") or []:
            prof.company = prof.company or _text(row.get("corp_name"))
            fields = {}
            for key, src in mapping.items():
                v = _text(row.get(src))
                if v:
                    fields[key] = v
            when = _kdate(row.get(mapping.get("date", "")))
            # 날짜도 내용도 없는 행은 버린다(다른 API 들에서 반복된 빈 행 패턴).
            if not when and not fields:
                continue
            prof.events.append(DistressEvent(
                kind=label, severity=severity,
                rcept_no=_text(row.get("rcept_no")),
                date=when, fields=fields))

    prof.events.sort(key=lambda e: e.date, reverse=True)
    return prof


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "001470"
    print(build(tk).render())
