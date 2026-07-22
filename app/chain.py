"""이벤트 체인 — 개별 공시를 사건 스토리로 잇는다.

## 왜 추론이 아니라 파싱인가 (2026.07.18 실측)

기획서는 체인을 "우리가 재구성한다"고 봤다. 실측해 보니 **공시가 이미 링크를 들고 있다.**
거래소(KRX) 수시공시는 본문에 `※관련공시` 절이 있고, 그 사채의 생애 전체를 나열한다:

    ※관련공시
    2023-11-17 전환사채권발행결정(제33회차)
    2023-11-24 증권 발행결과(자율공시)
    2025-03-14 전환가액의조정
    2025-05-23 전환사채(해외전환사채포함)발행후만기전사채취득
    2025-08-25 전환가액의조정

표본 조사 결과 (2026.06.15~07.17):

| 공시 유형 | 출처 | 관련공시 보유 |
|---|---|---|
| 전환청구권행사 | 거래소 | **6/6** |
| 전환가액의조정 | 거래소 | **6/6** |
| 발행후만기전사채취득 | 거래소 | **6/6** |
| 증권발행결과(자율공시) | 거래소 | **6/6** |
| 주요사항보고서(전환사채권발행결정) | 금감원 | **0/5** |

→ **체인은 역방향으로 세운다.** 발행 공시 자체는 링크가 없지만, 이후의 모든 생애 이벤트가
발행결정을 되가리킨다. 나중 이벤트를 모아 관련공시를 파싱하면 체인이 복원된다.

## 왜 회차만으로는 안 되는가

처음엔 제목의 회차를 조인 키로 쓰려 했으나 실측에서 무너졌다:

    전환사채권발행결정   제목에 회차 있음  **1%** (177건 중 2건)
    전환청구권행사       50%
    전환가액의조정        44%
    매수선택권행사자지정    0%

원문도 마찬가지다 — 발행결정 3건 중 2건(다보링크·넥스트칩)은 문서 어디에도 회차 표기가
없다. "제6,7,8회차" 처럼 한 공시가 여러 회차를 묶기도 한다.
→ 회차는 **보조 식별자**로만 쓰고, 1차 연결은 관련공시 절에 의존한다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import document
from dart_client import DartClient

# 관련공시 절: "관련공시" 이후 "YYYY-MM-DD 공시명" 이 반복된다.
RE_RELATED_BLOCK = re.compile(r"관련공시(.{0,2000})", re.S)
# 관련공시 절 뒤에 다른 표가 이어진다. 끊지 않으면 표의 날짜(상장예정일 등)를 관련공시로
# 오인해 "2026-07-15 4 무기명식 무보증 사모 전환사채 1,500,000,000원..." 같은 가짜 항목이 생긴다.
RE_BLOCK_END = re.compile(r"(일별\s*전환청구내역|전환사채\s*잔액|일별\s*신주인수권|미전환사채)")
# 제목에 숫자가 들어간다("전환사채권발행결정(제4회차)"). 초기 구현이 제목을 [^\d] 로 잡아
# 회차가 붙은 항목을 통째로 흘렸고, 하필 **발행결정이 전부 누락**됐다(13건 중 5건만 파싱).
# 체인의 기점이 사라지면 "발행 기록 없음" 이라는 오답이 나온다 — 다음 날짜 직전까지로 끊는다.
RE_RELATED_ITEM = re.compile(r"(\d{4})-(\d{2})-(\d{2})\s*(.+?)(?=\d{4}-\d{2}-\d{2}|$)", re.S)
RE_ROUND = re.compile(r"제\s*([\d,\s~\-]+?)\s*회")
# 유상증자 계열은 제목 없이 날짜만 준다: "※관련공시일 2026-05-29" (원 증자결정을 가리킨다).
# 1차발행가액결정 5/5, 최종발행가액확정 일부가 이 형식이라 별도로 잡지 않으면 통째로 놓친다.
RE_RELATED_DATE_ONLY = re.compile(r"관련공시일\s*(\d{4})-(\d{2})-(\d{2})")
UNKNOWN_TITLE = "(제목 미상 — 관련공시일만 표기)"

# 생애 이벤트 분류. 사채(CB/BW/EB)와 유상증자를 함께 덮는다 — 한 체인에 섞여 나오기도 한다.
# 위에서부터 먼저 맞는 것을 쓰므로 더 구체적인 규칙이 앞에 와야 한다.
LIFECYCLE_STAGES = (
    # --- 사채
    ("발행결정", ("전환사채권발행결정", "신주인수권부사채권발행결정", "교환사채권발행결정")),
    ("전환가조정", ("전환가액의조정", "전환가액ㆍ신주인수권행사가액")),
    ("전환청구", ("전환청구권행사", "전환청구권ㆍ신주인수권")),
    ("만기전취득", ("발행후만기전사채취득", "자기전환사채")),
    ("콜옵션행사", ("매수선택권행사자지정",)),
    # --- 유상증자
    ("증자결정", ("유상증자결정", "유무상증자결정", "무상증자결정")),
    # 발행가액은 1차 → 최종으로 두 번 나온다. **하향 확정이 악재 시그널**이라 별도 단계로 센다.
    ("발행가액", ("1차발행가액결정", "최종발행가액확정", "발행가액결정", "발행가액확정")),
    ("권리락", ("권리락",)),
    ("청약결과", ("청약결과",)),
    ("신주상장", ("신주상장", "추가상장")),
    # --- 공통 (사채·유증 모두 이 이름으로 나온다)
    ("발행결과", ("증권 발행결과", "증권발행결과", "발행결과", "발행실적")),
    ("증권신고서", ("증권신고서", "소액공모공시서류", "투자설명서")),
    ("참조", ()),          # 날짜만 표기된 참조 — 제목 미상
    ("기타", ()),
)


def stage_of(title: str) -> str:
    t = str(title or "")
    for stage, keywords in LIFECYCLE_STAGES:
        if any(k in t for k in keywords):
            return stage
    return "기타"


def parse_rounds(text: str) -> list[int]:
    """'(제6,7,8회차)' → [6,7,8] / '(제4회차, 제5회차)' → [4,5].

    두 표기가 모두 실제로 쓰인다. `search` 로 첫 매치만 보면 뒤쪽 회차를 잃는다
    (한울소재과학의 '제4회차, 제5회차' 에서 5가 사라졌다).
    """
    out: list[int] = []
    for m in RE_ROUND.finditer(text or ""):
        for part in re.split(r"[,\s~\-]+", m.group(1)):
            part = part.strip()
            if part.isdigit() and int(part) not in out:
                out.append(int(part))
    return sorted(out)


@dataclass
class RelatedRef:
    """관련공시 절의 한 줄."""
    date: str
    title: str
    rounds: list[int] = field(default_factory=list)
    stage: str = "기타"
    rcept_no: str | None = None        # 해소되면 채워진다

    def __str__(self) -> str:
        # 회차는 대개 제목 문자열에 이미 들어 있다. 중복 표기하지 않는다.
        return f"{self.date} [{self.stage}] {self.title}"


def parse_related(plain: str) -> list[RelatedRef]:
    """본문에서 ※관련공시 절을 뽑아 구조화한다. LLM 불필요 — 형식이 일정하다."""
    # 날짜만 표기하는 변형이 먼저다. "관련공시일" 은 "관련공시" 를 포함하므로,
    # 순서를 뒤집으면 일반 블록 규칙이 먼저 걸려 엉뚱하게 파싱된다.
    date_only = RE_RELATED_DATE_ONLY.search(plain)
    if date_only:
        y, mo, d = date_only.groups()
        return [RelatedRef(date=f"{y}-{mo}-{d}", title=UNKNOWN_TITLE, stage="참조")]

    block = RE_RELATED_BLOCK.search(plain)
    if not block:
        return []
    body = block.group(1)
    end = RE_BLOCK_END.search(body)
    if end:
        body = body[:end.start()]

    out: list[RelatedRef] = []
    for m in RE_RELATED_ITEM.finditer(body):
        y, mo, d, raw_title = m.groups()
        title = " ".join(raw_title.split()).strip(" ·-")
        if not title or len(title) < 3:
            continue
        out.append(RelatedRef(
            date=f"{y}-{mo}-{d}",
            title=title,
            rounds=parse_rounds(title),
            stage=stage_of(title),
        ))
        # 관련공시 절이 끝나고 다른 내용으로 넘어가면 날짜 패턴이 끊긴다.
        if len(out) > 40:
            break
    return out


# --------------------------------------------------------------------- 해소

def resolve_rcept(client: DartClient, ticker: str, ref: RelatedRef,
                  *, window_days: int = 3) -> str | None:
    """(종목, 날짜, 제목) → rcept_no.

    관련공시 절은 접수번호를 주지 않고 날짜+이름만 준다. list.json 을 좁은 창으로
    조회해 되찾는다. 3개월 상한이 있으므로 창은 반드시 좁게.
    """
    try:
        target = datetime.strptime(ref.date, "%Y-%m-%d").date()
    except ValueError:
        return None

    rows, _ = client.list_disclosures(
        target - timedelta(days=window_days),
        target + timedelta(days=window_days),
        corp_cls=("Y", "K"),
    )
    same_ticker = [r for r in rows if r["ticker"] == ticker]

    # 제목이 없는 참조(관련공시일 변형)는 날짜로만 찾는다. 그 날짜의 자본조달 공시를
    # 집어 제목까지 채워 넣는다 — 날짜 하나만 남으면 체인에서 쓸모가 없다.
    if ref.title == UNKNOWN_TITLE:
        CAPITAL = ("증자", "사채", "발행가액", "증권신고서", "청약", "권리락")
        exact = [r for r in same_ticker if r["fileDate"] == ref.date]
        for row in exact or same_ticker:
            if any(k in row["title"] for k in CAPITAL):
                ref.title = row["title"]
                ref.stage = stage_of(row["title"])
                ref.rounds = parse_rounds(row["title"])
                return row["rceptNo"]
        return None

    # 제목 표기가 미묘하게 다르다("증권 발행결과" vs "증권발행결과") — 공백 제거 후 부분일치.
    key = ref.title.replace(" ", "")
    best = None
    for row in same_ticker:
        cand = row["title"].replace(" ", "")
        if key in cand or cand in key:
            if row["fileDate"] == ref.date:
                return row["rceptNo"]          # 날짜까지 정확히 맞으면 즉시 확정
            best = best or row["rceptNo"]
    return best


# --------------------------------------------------------------------- 미전환 잔량

# 전환청구권행사 공시 말미의 「전환사채 잔액」 표.
# 헤더: 회차 | 발행당시 권면(전자등록)총액 | 신고일 현재 미전환사채 잔액 | 전환가액 | 전환가능 주식수
RE_OUTSTANDING = re.compile(
    r"미전환사채\s*잔액.{0,200}?"
    r"(\d+)\s+([\d,]{7,})\s*(?:KRW|원)?[^\d]{0,60}?([\d,]{4,})\s*(?:KRW|원)?"
    r"[^\d]{0,60}?([\d,]{2,})\s+([\d,]{2,})",
    re.S,
)


@dataclass
class Outstanding:
    """미전환 CB 잔량 — 기획서 ③ '열린 리스크'의 핵심 수치."""
    round_no: int | None
    issued: float | None            # 발행당시 총액
    remaining: float | None         # 미전환 잔액
    conv_price: float | None
    convertible_shares: float | None

    @property
    def converted_pct(self) -> float | None:
        if not self.issued or self.remaining is None:
            return None
        return round((self.issued - self.remaining) / self.issued * 100, 1)


def _num(s) -> float | None:
    try:
        return float(str(s).replace(",", "").strip())
    except (ValueError, AttributeError):
        return None


def parse_outstanding(plain: str) -> Outstanding | None:
    """전환청구권행사 공시에서 미전환 잔액을 뽑는다.

    이 표가 있으면 "작년 발행한 CB 지금 전환됐어?" 에 **수치로** 답할 수 있다.
    표 배치가 회사마다 흔들려 실패할 수 있으므로, 실패는 None 으로 정직하게 돌려준다
    (추정값을 만들어내지 않는다).
    """
    m = RE_OUTSTANDING.search(plain)
    if not m:
        return None
    rnd, issued, remaining, price, shares = m.groups()
    return Outstanding(
        round_no=int(rnd) if rnd.isdigit() else None,
        issued=_num(issued),
        remaining=_num(remaining),
        conv_price=_num(price),
        convertible_shares=_num(shares),
    )


# --------------------------------------------------------------------- 유상증자 발행가액

# 최종발행가액확정 공시는 1차·2차·확정가를 한 문서에 담는다. 실측(형지I&C 2026-07-07):
#   확정가액(원) 1,581 / 1차발행가(원) 2,030 / 2차발행가(원) 1,581
RE_PRICE_FINAL = re.compile(r"확정가액\s*\(?원\)?\s*([\d,]+)")
RE_PRICE_FIRST = re.compile(r"1차\s*발행가(?:액)?\s*\(?(?:원|1주당)\)?\s*([\d,]+)")
RE_PRICE_SECOND = re.compile(r"2차\s*발행가(?:액)?\s*\(?(?:원|1주당)\)?\s*([\d,]+)")
RE_SHARES = re.compile(r"주식수\s*\(?주\)?\s*([\d,]+)")


@dataclass
class IssuePrice:
    """유상증자 발행가액 추이.

    1차 → 확정 사이의 변동이 시그널이다. 청약 직전 주가가 빠지면 확정가가 내려가고,
    같은 조달금액을 맞추려면 주식을 더 찍어야 하니 희석이 커진다.
    **하향 확정은 악재 방향**으로 읽는 것이 통설이다.
    """
    first: float | None = None
    second: float | None = None
    final: float | None = None
    shares: float | None = None

    @property
    def change_pct(self) -> float | None:
        if not self.first or self.final is None:
            return None
        return round((self.final - self.first) / self.first * 100, 1)

    @property
    def direction(self) -> str | None:
        c = self.change_pct
        if c is None:
            return None
        if c < -1:
            return "하향"
        if c > 1:
            return "상향"
        return "유지"


def parse_issue_price(plain: str) -> IssuePrice | None:
    """발행가액 공시에서 1차·2차·확정가를 뽑는다.

    1차발행가액결정 공시엔 확정가가 없고, 최종발행가액확정 공시엔 셋 다 있다.
    없는 값은 지어내지 않고 None 으로 둔다.
    """
    def one(rx):
        m = rx.search(plain)
        return _num(m.group(1)) if m else None

    price = IssuePrice(
        first=one(RE_PRICE_FIRST),
        second=one(RE_PRICE_SECOND),
        final=one(RE_PRICE_FINAL),
        shares=one(RE_SHARES),
    )
    if price.first is None and price.final is None:
        return None
    return price


@dataclass
class Chain:
    ticker: str
    company: str
    seed_rcept: str
    events: list[RelatedRef] = field(default_factory=list)
    outstanding: Outstanding | None = None
    issue_price: IssuePrice | None = None
    # 시드 공시 자신도 사건이다. 관련공시 절은 **자기 자신을 나열하지 않으므로**,
    # 이걸 빼먹으면 전환청구권행사 공시를 읽고도 "전환청구 기록 없음" 이라고 답하게 된다
    # (휴젤 케이스에서 실제로 그랬다).
    seed_title: str = ""

    @property
    def seed_stage(self) -> str:
        return stage_of(self.seed_title) if self.seed_title else "기타"

    @property
    def all_stages(self) -> set[str]:
        stages = {e.stage for e in self.events}
        if self.seed_title:
            stages.add(self.seed_stage)
        return stages

    @property
    def rounds(self) -> list[int]:
        seen: list[int] = []
        for e in self.events:
            for r in e.rounds:
                if r not in seen:
                    seen.append(r)
        return sorted(seen)

    @property
    def open_risks(self) -> list[str]:
        """미결 이벤트 — 기획서 ③ '열린 리스크'.

        발행은 됐는데 전환·상환 기록이 없으면 미전환 잔량이 남아 있다는 뜻이다.
        (정확한 잔량은 별도 집계가 필요하고, 여기서는 '추적 필요' 표시까지만 한다.)
        """
        stages = self.all_stages
        risks = []
        o = self.outstanding
        if o and o.remaining:
            pct = o.converted_pct
            risks.append(
                f"미전환 잔액 {o.remaining:,.0f}원"
                + (f" (발행액 {o.issued:,.0f}원 중 {pct}% 전환됨)" if pct is not None else "")
                + (f", 전환가 {o.conv_price:,.0f}원 · 전환가능 {o.convertible_shares:,.0f}주"
                   if o.conv_price and o.convertible_shares else "")
            )
        elif "발행결정" in stages and "전환청구" not in stages:
            risks.append("발행 이후 전환청구 기록 없음 — 미전환 잔량 추적 필요")

        p = self.issue_price
        if p and p.change_pct is not None:
            note = " (청약 직전 주가 약세 → 희석 확대)" if p.direction == "하향" else ""
            risks.append(
                f"발행가액 {p.direction}: 1차 {p.first:,.0f}원 → 확정 {p.final:,.0f}원 "
                f"({p.change_pct:+.1f}%){note}"
            )

        n_amend = sum(1 for e in self.events if e.stage == "증자결정")
        if n_amend >= 3:
            # 증자결정이 반복 등장하면 대개 정정이다. 조건이 흔들렸다는 뜻이라 따로 세운다.
            risks.append(f"증자결정 공시 {n_amend}회 — 정정 반복(조건 변경 이력 확인 필요)")
        if "전환가조정" in stages:
            n = sum(1 for e in self.events if e.stage == "전환가조정")
            risks.append(f"전환가액 조정 {n}회 — 리픽싱 발동 이력(희석 압력 증가)")
        if "콜옵션행사" in stages:
            risks.append("매수선택권 행사자 지정 — 지배구조 영향 확인 필요")
        return risks

    def render(self) -> str:
        lines = [f"[{self.company} {self.ticker}] 이벤트 체인 "
                 f"({len(self.events)}건" +
                 (f", 제{','.join(map(str, self.rounds))}회차)" if self.rounds else ")")]
        for e in sorted(self.events, key=lambda x: x.date):
            mark = "*" if e.rcept_no == self.seed_rcept else " "
            lines.append(f"  {mark} {e}")
        if self.seed_title:
            lines.append(f"  > (조회한 공시) [{self.seed_stage}] {self.seed_title}")
        for r in self.open_risks:
            lines.append(f"  ! {r}")
        return "\n".join(lines)


def build_chain(rcept_no: str, ticker: str, company: str = "", *,
                seed_title: str = "", resolve: bool = False,
                client: DartClient | None = None) -> Chain:
    """한 공시에서 출발해 그 사채의 생애 체인을 복원한다.

    `resolve=True` 면 각 관련공시의 접수번호까지 되찾는다(공시당 API 호출이 붙으므로
    기본은 끄고, 링크가 필요한 화면에서만 켠다).
    """
    plain = document.fetch_plain(rcept_no)
    events = parse_related(plain)

    if resolve:
        client = client or DartClient()
        for ev in events:
            ev.rcept_no = resolve_rcept(client, ticker, ev)

    return Chain(ticker=ticker, company=company, seed_rcept=rcept_no,
                 events=events, outstanding=parse_outstanding(plain),
                 issue_price=parse_issue_price(plain), seed_title=seed_title)


if __name__ == "__main__":
    import sys
    from dart_client import DartClient as _C

    rc = sys.argv[1] if len(sys.argv) > 1 else "20260715900640"
    tk = sys.argv[2] if len(sys.argv) > 2 else "377480"
    print(build_chain(rc, tk, "(seed)").render())
