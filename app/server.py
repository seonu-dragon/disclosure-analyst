"""평가용 API 서버 — 예선 제출물 3종 중 하나.

## 설계 전제

예선은 **심사 측이 우리가 띄운 서버에 비공개 질의를 던져** 채점한다. 그래서 정확도만큼
**죽지 않는 것**이 점수다:

- 타임아웃 = 그 문항 0점. 정확한 답을 늦게 주는 것보다 **덜 정확해도 제때** 주는 게 낫다.
- LLM 이 느리거나 죽어도 결정적 렌더러로 답이 나가야 한다(폴백이 곧 점수).
- 예외가 나도 500 을 던지지 않는다. **정직한 '답할 수 없음' 이 크래시보다 낫다.**

## 의존성 없음

표준 라이브러리 `http.server` 만 쓴다. 평가 환경에 무엇이 깔려 있을지 모르고, 설치 실패는
곧 0점이다. 단일 파일 + SQLite 로 옮길 수 있게 유지한다.

## 규격 미확정

엔드포인트 형태·요청 스키마는 08.06 설명회에서 확정된다. 그때 맞추기 쉽도록
**질의 처리(`answer_query`)와 HTTP 표현을 분리**해 둔다.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import config

# 테스트용 채팅 UI. 채점 서버와 무관한 편의 자산이라, 없으면 조용히 건너뛴다.
_UI_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui.html")

# 응답 예산. 초과하면 경고를 붙인다(부드러운 한계). env 로 조정 가능.
try:
    SOFT_TIMEOUT_MS = int(config.get("SOFT_TIMEOUT_MS") or 8_000)
except (TypeError, ValueError):
    SOFT_TIMEOUT_MS = 8_000
# **하드 예산.** 이 시간을 넘기면 워커가 아직 돌더라도 정직한 시간초과 응답을 즉시 돌려준다.
# 평가 서버가 한 질의에서 무한 대기하면 그 문항만이 아니라 서버 전체가 막힌다 — 병리적
# hang(외부 소스 무응답 등)을 여기서 끊는다. 규격(질의당 제한)은 08.06 확정이라 넉넉히
# 두고 env 로 조정 가능하게 한다.
try:
    HARD_TIMEOUT_MS = int(config.get("HARD_TIMEOUT_MS") or 25_000)
except (TypeError, ValueError):
    HARD_TIMEOUT_MS = 25_000

_STARTED = time.time()
_STATS = {"requests": 0, "errors": 0, "fallbacks": 0, "timeouts": 0, "total_ms": 0}
# ThreadingHTTPServer 는 요청마다 스레드를 띄운다 — 카운터 증분이 경쟁하지 않게 잠근다.
_STATS_LOCK = threading.Lock()

# 요청 본문 상한. Content-Length 를 그대로 신뢰해 전량 읽으면 거대 본문에 메모리가
# 소진된다. 채점 질의는 몇 KB 를 넘을 이유가 없다.
MAX_BODY_BYTES = 1_000_000

# LLM 응답 다듬기(문장 생성) 사용 여부. 결정적 렌더러가 항상 1차 답을 만들고, 이 플래그가
# 켜져 있으면 규정 준수(HCX) 백엔드로 문장만 다듬는다. 실패하면 결정적 답이 그대로 나간다
# (폴백=점수). 기본 꺼짐 — HCX 키 수령·검증 후 USE_LLM=1 로 켠다.
USE_LLM = (config.get("USE_LLM") or "0") == "1"


def _bump(key: str, amount: int = 1) -> None:
    with _STATS_LOCK:
        _STATS[key] += amount

# 컴플라이언스 면책 — 모든 응답에 싣는다. "투자자문 아님"을 명시해 유사투자자문 논란을 막고
# 근거 검증 의무를 분명히 한다. 실배포 시 법무 검토문으로 교체한다.
DISCLAIMER = (
    "본 서비스는 공시·시세에 근거한 정보 정리·분석을 제공하며, 투자자문·투자권유·"
    "종목추천이 아닙니다. 수치는 공시 원문 대조로 검증하시기 바라며, 데이터는 지연·"
    "불완전할 수 있습니다. 투자 판단과 그 결과의 책임은 이용자 본인에게 있습니다."
)


def _error_answer(exc: Exception) -> dict:
    return {
        "answer": "질의를 처리하는 중 오류가 발생했습니다. "
                  "질문을 조금 더 구체적으로 다시 말씀해 주세요.",
        "citations": [], "sources": [],
        "backend": "error", "refused": False,
        "clarifying": False, "noRecords": False,
        "error": f"{type(exc).__name__}",
    }


def _timeout_answer() -> dict:
    return {
        "answer": "요청 처리가 응답 예산 시간을 초과했습니다. 회사·기간·공시 유형을 "
                  "더 좁혀 다시 질문해 주시면 제때 답변드릴 수 있습니다.",
        "citations": [], "sources": [],
        "backend": "timeout", "refused": False,
        "clarifying": False, "noRecords": False, "timedOut": True,
    }


_NUM_RUN = re.compile(r"\d[\d,.]*\d|\d")


def _polish_with_llm(out: dict, query: str) -> dict:
    """결정적 답변을 LLM 으로 다듬는다. 실패·검증 불통과 시 원본을 그대로 둔다.

    반환각 원칙: LLM 은 **문장만** 다듬는다. 다듬은 결과에 원본에 없던 숫자가 하나라도
    생기면 폐기한다 — 숫자는 경로 A(정형)에서 온 것이고 LLM 이 만들 수 없다.
    """
    if out.get("refused") or out.get("clarifying") or out.get("noRecords"):
        return out                         # 거절·되묻기·부재 답변은 다듬을 내용이 없다
    base = out.get("answer") or ""
    if not base.strip():
        return out
    try:
        import llm as llm_mod
        backend = llm_mod.get_llm()
        if not getattr(backend, "compliant", False):
            return out                     # 규정 위반 백엔드로는 생성 경로를 태우지 않는다
        polished = backend.complete([
            llm_mod.Message("system",
                            "너는 금융 공시 분석 결과를 다듬는 편집자다. 아래 원문 답변의 "
                            "숫자·날짜·회사명·근거 표기를 절대 바꾸거나 추가하지 말고, "
                            "문장 흐름만 자연스럽게 다듬어라. 새 사실을 만들지 마라."),
            llm_mod.Message("user", f"질문: {query}\n\n원문 답변:\n{base}"),
        ], temperature=0.1).text.strip()
        if not polished:
            raise RuntimeError("빈 응답")
        # 검증 — 원본에 없는 숫자 토큰이 생기면 환각으로 간주하고 폐기한다.
        src_nums = set(_NUM_RUN.findall(base))
        new_nums = set(_NUM_RUN.findall(polished))
        if new_nums - src_nums:
            raise RuntimeError("원본에 없는 수치 생성")
        out["answer"] = polished
        out["backend"] = "hcx"
    except Exception as exc:
        _bump("fallbacks")                 # LLM 실패 → 결정적 답 그대로(폴백=점수)
        out.setdefault("warnings", []).append(
            f"LLM 다듬기 생략({type(exc).__name__}) — 결정적 답변으로 응답")
    return out


def answer_query(query: str, *, use_llm: bool | None = None) -> dict:
    """질의 → 응답 dict. HTTP 와 무관하게 테스트 가능하도록 분리한다.

    처리를 **데몬 워커 스레드**에서 돌리고 하드 예산까지만 기다린다. 초과하면 워커가
    계속 돌더라도(결과는 버린다) 정직한 시간초과 응답을 돌려준다 — 서버가 한 질의에
    무한히 붙잡히지 않게 하는 것이 예선 점수의 전제다. Python 스레드는 강제 종료할 수
    없으므로 워커는 daemon 으로 두어 프로세스 종료를 막지 않게 한다.

    use_llm 이 None 이면 env USE_LLM 을 따른다. LLM 다듬기도 워커 안에서 돌므로
    하드 예산의 보호를 받는다.
    """
    started = time.monotonic()
    box: dict = {}
    llm_on = USE_LLM if use_llm is None else use_llm

    def _work() -> None:
        import render
        try:
            result = render.answer(query)
            if llm_on:
                result = _polish_with_llm(result, query)
            box["out"] = result
        except Exception as exc:          # 크래시 대신 정직한 실패. 스택은 로그로만.
            traceback.print_exc()
            box["error"] = exc

    worker = threading.Thread(target=_work, name="answer", daemon=True)
    worker.start()
    worker.join(HARD_TIMEOUT_MS / 1000)

    if worker.is_alive():                 # 하드 예산 초과 — 워커는 버린다
        _bump("timeouts")
        out = _timeout_answer()
    elif "error" in box:
        _bump("errors")
        out = _error_answer(box["error"])
    else:
        out = box.get("out") or _error_answer(RuntimeError("no result"))

    elapsed = int((time.monotonic() - started) * 1000)
    out["latencyMs"] = elapsed
    if not out.get("timedOut") and elapsed > SOFT_TIMEOUT_MS:
        out.setdefault("warnings", []).append(
            f"응답이 예산({SOFT_TIMEOUT_MS}ms)을 초과했습니다({elapsed}ms).")
    _bump("requests")
    _bump("total_ms", elapsed)
    out["disclaimer"] = DISCLAIMER          # 컴플라이언스 — 모든 응답에 면책 고지
    return out


def health() -> dict:
    """가동 확인 + 데이터 준비 상태. 평가 전 점검용."""
    import index_store

    info = {"status": "ok", "uptimeSec": int(time.time() - _STARTED)}
    try:
        info["index"] = index_store.coverage()
    except Exception as exc:
        info["status"] = "degraded"
        info["index"] = f"인덱스 조회 실패: {type(exc).__name__}"

    try:
        import llm as llm_mod
        backend = llm_mod.get_llm()
        info["llm"] = backend.name
        info["llmPolish"] = USE_LLM
        # 제출 시점에 임시 백엔드가 남아 있으면 실격 사유다. 눈에 띄게 표시한다.
        # 판별은 문자열이 아니라 어댑터의 compliant 속성으로 한다(이름 변경에 안전).
        if not getattr(backend, "compliant", False):
            info["status"] = "degraded"
            info["llmWarning"] = ("HyperCLOVA X 가 아닌 백엔드입니다. "
                                  "제출 전 반드시 전환할 것.")
    except Exception as exc:
        info["llm"] = f"확인 실패: {type(exc).__name__}"

    if _STATS["requests"]:
        info["avgLatencyMs"] = _STATS["total_ms"] // _STATS["requests"]
    info["stats"] = dict(_STATS)
    # 데이터 소스 활성 상태(라이선스 투명성) + 감사 로그 현황.
    info["sources"] = {
        "news": config.get("NEWS_ENABLED", "1") == "1",
        "reports": config.get("REPORTS_ENABLED", "1") == "1",
        "prices": "FinanceDataReader(EOD)",
    }
    try:
        import audit_log
        info["audit"] = audit_log.stats()
    except Exception:
        pass
    info["disclaimer"] = DISCLAIMER
    return info


def _decode_body(raw: bytes, content_type: str = "") -> str:
    """요청 본문 디코딩. **UTF-8 만 가정하지 않는다.**

    한국어 질의라 인코딩 사고가 나기 쉽고, 평가 측 클라이언트가 무엇을 보낼지 모른다.
    여기서 400 이 나면 그 문항은 그대로 0점이므로 관대하게 받는다.
    """
    charset = ""
    if "charset=" in content_type.lower():
        charset = content_type.lower().split("charset=", 1)[1].split(";")[0].strip()

    for enc in filter(None, (charset, "utf-8", "utf-8-sig", "cp949", "euc-kr")):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")     # 마지막 수단 — 깨져도 진행


def _fix_mojibake(q: str) -> str:
    """GET 쿼리스트링의 라틴-1 오해석 복구.

    percent-encoding 없이 원시 UTF-8 바이트가 URL 로 오면 http.server 가 latin-1 로
    해석해 한글이 깨진다. 비ASCII 문자가 전부 라틴-1 범위(U+0080~U+00FF)면 되돌려 본다.
    """
    non_ascii = [ch for ch in q if ord(ch) > 0x7F]
    if non_ascii and all(ord(ch) <= 0xFF for ch in non_ascii):
        try:
            repaired = q.encode("latin-1").decode("utf-8")
            if repaired != q:
                return repaired
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return q


class Handler(BaseHTTPRequestHandler):
    server_version = "DisclosureAnalyst/0.1"
    # 소켓 계층 가드 — 요청라인·헤더·본문 수신이 느리게 흐르면(slowloris) 하드 예산이
    # 닿기 전에 스레드가 영구 점유된다. rfile.read 등 소켓 대기를 여기서 끊는다.
    timeout = 30

    def _cors(self) -> None:
        # 테스트 UI 를 file:// 등 다른 오리진에서 열어도 조회되도록 허용한다.
        # 채점 규격이 확정되면(08.06) 조일 수 있으나, 읽기 전용 조회라 위험이 없다.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, code: int, html: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self._cors()
        self.end_headers()
        self.wfile.write(html)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self) -> None:
        # "500 을 던지지 않는다" 는 계약을 핸들러 전체에 보장한다. 내부 함수가 각자
        # 방어해도 /audit 분기·_send 자체의 예외는 여기 아니면 무응답 절단이 된다.
        try:
            self._get()
        except Exception:
            traceback.print_exc()
            try:
                self._send(200, _error_answer(RuntimeError("internal")))
            except Exception:
                pass                      # 소켓이 이미 죽었으면(BrokenPipe) 조용히 접는다

    def _get(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html", "/ui"):
            try:
                with open(_UI_PATH, "rb") as fh:
                    self._send_html(200, fh.read())
            except OSError:
                self._send(404, {"error": "ui.html 이 없습니다.",
                                 "hint": "app/ui.html 을 확인하세요.",
                                 "endpoints": ["GET /health", "GET /query?q=", "POST /query"]})
            return
        if parsed.path in ("/health", "/healthz"):
            self._send(200, health())
            return
        if parsed.path in ("/audit", "/audit/stats"):
            import audit_log
            self._send(200, audit_log.stats())
            return
        if parsed.path in ("/query", "/ask"):
            q = (parse_qs(parsed.query).get("q") or [""])[0]
            q = _fix_mojibake(q)
            if not q.strip():
                self._send(400, {"error": "q 파라미터가 비어 있습니다."})
                return
            out = answer_query(q)
            self._audit(q, out, parsed.path)
            self._send(200, out)
            return
        self._send(404, {"error": "not found",
                         "endpoints": ["GET /", "GET /health", "GET /audit",
                                       "GET /query?q=", "POST /query"]})

    def do_POST(self) -> None:
        try:
            self._post()
        except Exception:
            traceback.print_exc()
            try:
                self._send(200, _error_answer(RuntimeError("internal")))
            except Exception:
                pass

    def _post(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path not in ("/query", "/ask"):
            self._send(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                self._send(400, {"error": "요청 본문이 너무 큽니다.",
                                 "limitBytes": MAX_BODY_BYTES})
                return
            raw = self.rfile.read(length) if length else b"{}"
            data = json.loads(_decode_body(raw, self.headers.get("Content-Type", "")) or "{}")
        except Exception as exc:
            # 인코딩·형식 문제로 400 을 던지면 그 문항은 0점이다. 무엇이 문제인지 알려준다.
            self._send(400, {"error": "요청 본문을 해석하지 못했습니다.",
                             "detail": f"{type(exc).__name__}",
                             "hint": "UTF-8 JSON {\"query\": \"...\"} 형식으로 보내주세요."})
            return

        q = str(data.get("query") or data.get("q") or "").strip()
        if not q:
            self._send(400, {"error": "query 필드가 비어 있습니다."})
            return
        out = answer_query(q)
        self._audit(q, out, parsed.path)
        self._send(200, out)

    def _audit(self, query: str, out: dict, path: str) -> None:
        try:
            import audit_log
            remote = self.client_address[0] if self.client_address else ""
            audit_log.record(query, out, remote=remote, path=path)
        except Exception:
            pass

    def log_message(self, fmt, *args):
        # 기본 로거는 stderr 를 시끄럽게 만든다. 요청 라인만 간결하게.
        print(f"[{self.log_date_time_string()}] {fmt % args}")


def _refresh_index_async() -> None:
    """기동 시 인덱스 증분 갱신(백그라운드).

    인덱스는 수동 CLI 로만 갱신돼 왔고, 마지막 실행 이후의 공시는 '최근 공시' 질의에서
    통째로 빠진다 — 평가 당일 며칠 낡은 답을 내는 구멍. 기본 켜짐(INDEX_REFRESH_ON_START=0
    으로 끔). 서빙을 막지 않도록 데몬 스레드에서 돌리고, 실패해도 기존 인덱스로 계속 간다.
    """
    if (config.get("INDEX_REFRESH_ON_START") or "1") != "1":
        return

    def _run() -> None:
        try:
            from datetime import date, timedelta
            import index_store
            days = int(config.get("INDEX_REFRESH_DAYS") or 10)
            end = date.today()
            res = index_store.ingest_range(end - timedelta(days=days), end, verbose=False)
            print(f"[server] 인덱스 증분 갱신 완료: +공시 {res.disclosures}건 "
                  f"· +이벤트 {res.events}건 ({days}일 창)")
        except Exception as exc:
            print(f"[server] 인덱스 증분 갱신 실패(기존 인덱스로 계속): "
                  f"{type(exc).__name__}: {exc}")

    threading.Thread(target=_run, name="index-refresh", daemon=True).start()


def serve(host: str = "0.0.0.0", port: int = 8765) -> None:
    _refresh_index_async()
    # 워밍업 — 첫 질의가 색인·매핑 로딩으로 느려지면 그 문항이 손해다.
    try:
        answer_query("워밍업")
        with _STATS_LOCK:
            _STATS.update({"requests": 0, "errors": 0, "fallbacks": 0,
                           "timeouts": 0, "total_ms": 0})
        print("[server] 워밍업 완료")
    except Exception as exc:
        print(f"[server] 워밍업 실패(계속 진행): {type(exc).__name__}: {exc}")

    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"[server] http://{host}:{port}  (GET /health, POST /query)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[server] 종료")


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    # 기본값을 serve()·API.md 와 일치시킨다(평가 서버는 외부에서 접근돼야 한다).
    # 로컬 전용으로 띄우려면 --host 127.0.0.1 을 명시할 것.
    ap.add_argument("--host", default="0.0.0.0")
    # 8080 은 이 개발 PC 에서 시스템 앱(ApplicationWebServer)이 점유 — 기본값을 비켜 둔다.
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--selftest", action="store_true", help="서버 없이 질의 처리만 점검")
    args = ap.parse_args()

    if args.selftest:
        for q in ["다보링크가 2026년 7월에 발행한 전환사채 조건 알려줘",
                  "삼성전자가 전환사채를 발행했을 당시의 주가 변화를 설명해줘",
                  "다보링크 주가가 다음 주에 오를까?",
                  ""]:
            out = answer_query(q) if q else {"skip": True}
            print(f"\nQ: {q!r}\n  {json.dumps(out, ensure_ascii=False)[:220]}")
        print("\n--- health")
        print(json.dumps(health(), ensure_ascii=False, indent=2))
    else:
        serve(args.host, args.port)
