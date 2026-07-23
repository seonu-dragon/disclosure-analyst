"""DART Open API 클라이언트.

Mir_US_Stocks/scripts/build_kr_disclosures.py 에서 검증된 패턴을 가져와 재사용한다.
가져온 것: 벌크 list.json 조회(종목별 호출 금지), corpCode.xml 매핑, 오류를 조용히
삼키지 않는 통계 반환.

새로 넣은 것 — 실측으로 확인한 제약:
- **조회 기간 상한 약 3개월**. bgn_de 를 6개월 전으로 두면 status 100 으로 전건 실패한다
  (20260417~20260717 성공 / 20260117~20260717 실패). 이벤트 스터디용 과거 수집은
  반드시 창을 쪼개야 한다 → `iter_windows` 가 담당.
- 디스크 캐시. 같은 공시를 반복 조회하면 API 쿼터만 태운다.
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, timedelta

import config

BASE = "https://opendart.fss.or.kr/api"
UA = "Disclosure-Analyst/0.1"

# 실측 상한은 3개월. 경계에서 밀리지 않도록 여유를 둔다.
MAX_WINDOW_DAYS = 80


def iter_windows(begin: date, end: date, days: int = MAX_WINDOW_DAYS):
    """[begin, end] 를 API 상한 이하 구간으로 쪼갠다."""
    cur = begin
    while cur <= end:
        stop = min(cur + timedelta(days=days - 1), end)
        yield cur, stop
        cur = stop + timedelta(days=1)


def ymd(d: date) -> str:
    return d.strftime("%Y%m%d")


def fmt_date(rcept_dt) -> str:
    s = str(rcept_dt or "").strip()
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 else s


class DartError(RuntimeError):
    pass


# 신선도 TTL(시간). 무기한 캐시는 두 가지를 썩힌다 — ① 목록(list.json)은 새 공시가
# 올라와도 어제 받은 목록을 영원히 재사용하고, ② status 013("데이터 없음") 캐시는 이후
# 실제 공시가 떠도 계속 "없음" 으로 답한다(거짓 부재). 정형 상세(과거 공시의 값)는
# 불변이므로 TTL 을 두지 않는다. 평가 당일 신선도가 필요하면 env 로 더 줄인다.
try:
    _FRESH_TTL_H = float(config.get("DART_CACHE_TTL_H") or 24)
except (TypeError, ValueError):
    _FRESH_TTL_H = 24.0


@dataclass
class DartClient:
    api_key: str = field(default_factory=config.dart_key)
    cache: bool = True
    min_interval: float = 0.06        # 초당 ~16회. DART 일일 쿼터(2만)를 태우지 않게.
    _last_call: float = field(default=0.0, init=False)

    # ------------------------------------------------------------------ 저수준
    def _cache_path(self, path: str, params: dict):
        key = hashlib.md5(
            (path + json.dumps(params, sort_keys=True, ensure_ascii=False)).encode("utf-8")
        ).hexdigest()
        d = config.CACHE_DIR / path.split(".")[0]
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{key}.json"

    @staticmethod
    def _cache_fresh(cp, data: dict, path: str, params: dict) -> bool:
        """이 캐시를 재사용해도 되는가.

        TTL 은 **새 공시가 결과를 바꿀 수 있는 조회**에만 적용한다:
        목록(list*)이거나 부재(013) 응답이면서, 조회창이 열려 있거나(end_de 없음)
        창의 끝이 최근 7일 안인 경우. 끝이 오래전에 닫힌 창은 결과가 불변이므로
        재조회는 쿼터 낭비다. 정형 상세(과거 공시의 값)도 불변 — TTL 없음.
        """
        is_listing = path.startswith("list")
        is_absent = str(data.get("status")) == "013"
        if not (is_listing or is_absent):
            return True
        end = str(params.get("end_de") or "")
        if len(end) == 8 and end.isdigit():
            end_date = f"{end[:4]}-{end[4:6]}-{end[6:8]}"
            cutoff = (date.today() - timedelta(days=7)).isoformat()
            if end_date < cutoff:
                return True                           # 닫힌 과거 창 — 불변
        try:
            age_h = (time.time() - cp.stat().st_mtime) / 3600
        except OSError:
            return False
        return age_h <= _FRESH_TTL_H

    def get(self, path: str, params: dict) -> dict:
        """DART API 호출. status 는 호출자가 판단하도록 그대로 돌려준다."""
        cp = self._cache_path(path, params) if self.cache else None
        if cp is not None and cp.exists():
            try:
                data = json.loads(cp.read_text(encoding="utf-8"))
                if self._cache_fresh(cp, data, path, params):
                    return data
            except Exception:
                pass                                  # 캐시가 깨졌으면 그냥 다시 받는다

        gap = time.monotonic() - self._last_call
        if gap < self.min_interval:
            time.sleep(self.min_interval - gap)
        self._last_call = time.monotonic()

        query = {**params, "crtfc_key": self.api_key}
        url = f"{BASE}/{path}?{urllib.parse.urlencode(query)}"
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=40) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        # 성공 응답만 캐시한다. 013(데이터 없음)도 사실이므로 캐시 대상.
        if cp is not None and str(data.get("status")) in ("000", "013"):
            cp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return data

    # ------------------------------------------------------------------ corp map
    def corp_map(self) -> dict[str, str]:
        """종목코드(6자리) → corp_code. 상세 API 는 전부 corp_code 를 요구한다."""
        import io
        import zipfile
        import xml.etree.ElementTree as ET

        cached = config.CACHE_DIR / "corp_map.json"
        if cached.exists():
            return json.loads(cached.read_text(encoding="utf-8"))

        url = f"{BASE}/corpCode.xml?crtfc_key={self.api_key}"
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as resp:
            blob = resp.read()
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            with zf.open("CORPCODE.xml") as fh:
                root = ET.parse(fh).getroot()

        out: dict[str, str] = {}
        names: dict[str, str] = {}
        for node in root.findall("list"):
            stock = (node.findtext("stock_code") or "").strip()
            corp = (node.findtext("corp_code") or "").strip()
            name = (node.findtext("corp_name") or "").strip()
            if stock and corp:
                out[stock.zfill(6)] = corp
                names[stock.zfill(6)] = name
        if not out:
            raise DartError("corpCode.xml 파싱 결과가 비었다.")

        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        (config.CACHE_DIR / "corp_names.json").write_text(
            json.dumps(names, ensure_ascii=False), encoding="utf-8"
        )
        return out

    # ------------------------------------------------------------------ 공시 목록
    def list_disclosures(
        self,
        begin: date,
        end: date,
        corp_cls: tuple[str, ...] = ("Y", "K"),
        title_filter: str | None = None,
        max_pages: int = 250,
    ) -> tuple[list[dict], dict[str, int]]:
        """기간 내 공시 목록. 창을 자동으로 쪼개 API 3개월 상한을 넘긴다.

        종목별로 호출하지 않고 법인구분 단위로 벌크 조회한다 — Mir 에서 종목별 호출을
        하다가 corp_code 목록 앞 120개만 커버해 삼성전자조차 빠졌던 전례가 있다.
        """
        rows: list[dict] = []
        errors: dict[str, int] = {}
        seen: set[str] = set()

        for w_begin, w_end in iter_windows(begin, end):
            for cls in corp_cls:
                page = 1
                while page <= max_pages:
                    try:
                        data = self.get("list.json", {
                            "bgn_de": ymd(w_begin),
                            "end_de": ymd(w_end),
                            "corp_cls": cls,
                            "page_no": str(page),
                            "page_count": "100",
                        })
                    except Exception as exc:
                        k = f"request:{type(exc).__name__}"
                        errors[k] = errors.get(k, 0) + 1
                        break

                    status = str(data.get("status") or "")
                    if status == "013":
                        break                                  # 해당 없음
                    if status != "000":
                        k = f"{cls}:{status}:{data.get('message') or ''}"
                        errors[k] = errors.get(k, 0) + 1
                        break

                    for row in data.get("list") or []:
                        report = str(row.get("report_nm") or "").strip()
                        if title_filter and title_filter not in report:
                            continue
                        rcept = str(row.get("rcept_no") or "").strip()
                        if rcept and rcept in seen:
                            continue
                        if rcept:
                            seen.add(rcept)
                        rows.append({
                            "rceptNo": rcept,
                            "corpCode": str(row.get("corp_code") or "").strip(),
                            "ticker": str(row.get("stock_code") or "").strip().zfill(6),
                            "company": str(row.get("corp_name") or "").strip(),
                            "title": report,
                            "corpCls": str(row.get("corp_cls") or "").strip(),
                            "filer": str(row.get("flr_nm") or "").strip(),
                            "fileDate": fmt_date(row.get("rcept_dt")),
                            "remark": str(row.get("rm") or "").strip(),
                            "link": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept}",
                        })

                    if page >= int(data.get("total_page") or 1):
                        break
                    page += 1
                else:
                    # 캡에 걸리면 조회 기간이 조용히 잘린다. title_filter 는 서버가 아니라
                    # 여기서 거르므로, 필터가 있어도 전체 페이지를 다 돌아야 한다 —
                    # 코스닥 2.5개월이면 1만7천건이라 캡 60 으로는 절반도 못 봤다.
                    errors[f"{cls}:page-cap"] = max_pages
                    print(f"[DART] 경고: {cls} {ymd(w_begin)}~{ymd(w_end)} 페이지 캡 "
                          f"{max_pages} 도달 — 결과가 잘렸다. max_pages 를 올릴 것.")

        rows.sort(key=lambda r: (r.get("fileDate") or "", r.get("ticker") or ""), reverse=True)
        return rows, errors

    def list_by_corp(self, corp_code: str, begin: date, end: date,
                     *, title_filter: str | None = None,
                     max_pages: int = 30) -> list[dict]:
        """한 법인의 공시 목록.

        **`corp_code` 를 주면 3개월 창 제한이 걸리지 않는다** (실측: 6년치 569건이 6페이지,
        페이지당 ~150ms). 벌크 조회는 코스닥 2.5개월만 해도 1만7천건을 페이징해야 하므로,
        회사가 특정된 질의는 반드시 이 경로로 온다 — 평가 서버 지연 예산이 여기서 갈린다.
        """
        rows: list[dict] = []
        page = 1
        while page <= max_pages:
            data = self.get("list.json", {
                "corp_code": corp_code,
                "bgn_de": ymd(begin),
                "end_de": ymd(end),
                "page_no": str(page),
                "page_count": "100",
            })
            if str(data.get("status")) != "000":
                break
            for row in data.get("list") or []:
                report = str(row.get("report_nm") or "").strip()
                if title_filter and title_filter not in report:
                    continue
                rcept = str(row.get("rcept_no") or "").strip()
                rows.append({
                    "rceptNo": rcept,
                    "corpCode": str(row.get("corp_code") or "").strip(),
                    "ticker": str(row.get("stock_code") or "").strip().zfill(6),
                    "company": str(row.get("corp_name") or "").strip(),
                    "title": report,
                    "corpCls": str(row.get("corp_cls") or "").strip(),
                    "filer": str(row.get("flr_nm") or "").strip(),
                    "fileDate": fmt_date(row.get("rcept_dt")),
                    "remark": str(row.get("rm") or "").strip(),
                    "link": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept}",
                })
            if page >= int(data.get("total_page") or 1):
                break
            page += 1
        rows.sort(key=lambda r: r.get("fileDate") or "", reverse=True)
        return rows

    # ------------------------------------------------------------------ 상세
    def event_detail(self, api: str, corp_code: str, begin: date, end: date) -> list[dict]:
        """주요사항보고서 주요정보(DS005) 상세. 창 분할 포함."""
        out: list[dict] = []
        for w_begin, w_end in iter_windows(begin, end):
            data = self.get(f"{api}.json", {
                "corp_code": corp_code,
                "bgn_de": ymd(w_begin),
                "end_de": ymd(w_end),
            })
            if str(data.get("status")) != "000":
                continue
            out.extend(data.get("list") or [])
        return out
