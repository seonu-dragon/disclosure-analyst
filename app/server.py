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
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import config

# 응답 예산. 초과하면 경고를 붙인다(부드러운 한계).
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


def answer_query(query: str, *, use_llm: bool = False) -> dict:
    """질의 → 응답 dict. HTTP 와 무관하게 테스트 가능하도록 분리한다.

    처리를 **데몬 워커 스레드**에서 돌리고 하드 예산까지만 기다린다. 초과하면 워커가
    계속 돌더라도(결과는 버린다) 정직한 시간초과 응답을 돌려준다 — 서버가 한 질의에
    무한히 붙잡히지 않게 하는 것이 예선 점수의 전제다. Python 스레드는 강제 종료할 수
    없으므로 워커는 daemon 으로 두어 프로세스 종료를 막지 않게 한다.
    """
    started = time.monotonic()
    box: dict = {}

    def _work() -> None:
        import render
        try:
            box["out"] = render.answer(query)
        except Exception as exc:          # 크래시 대신 정직한 실패. 스택은 로그로만.
            traceback.print_exc()
            box["error"] = exc

    worker = threading.Thread(target=_work, name="answer", daemon=True)
    worker.start()
    worker.join(HARD_TIMEOUT_MS / 1000)

    if worker.is_alive():                 # 하드 예산 초과 — 워커는 버린다
        _STATS["timeouts"] += 1
        out = _timeout_answer()
    elif "error" in box:
        _STATS["errors"] += 1
        out = _error_answer(box["error"])
    else:
        out = box.get("out") or _error_answer(RuntimeError("no result"))

    elapsed = int((time.monotonic() - started) * 1000)
    out["latencyMs"] = elapsed
    if not out.get("timedOut") and elapsed > SOFT_TIMEOUT_MS:
        out.setdefault("warnings", []).append(
            f"응답이 예산({SOFT_TIMEOUT_MS}ms)을 초과했습니다({elapsed}ms).")
    _STATS["requests"] += 1
    _STATS["total_ms"] += elapsed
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
        # 제출 시점에 임시 백엔드가 남아 있으면 실격 사유다. 눈에 띄게 표시한다.
        if "임시" in backend.name or backend.name == "stub":
            info["status"] = "degraded"
            info["llmWarning"] = ("HyperCLOVA X 가 아닌 백엔드입니다. "
                                  "제출 전 반드시 전환할 것.")
    except Exception as exc:
        info["llm"] = f"확인 실패: {type(exc).__name__}"

    if _STATS["requests"]:
        info["avgLatencyMs"] = _STATS["total_ms"] // _STATS["requests"]
    info["stats"] = dict(_STATS)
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


class Handler(BaseHTTPRequestHandler):
    server_version = "DisclosureAnalyst/0.1"

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/health", "/healthz"):
            self._send(200, health())
            return
        if parsed.path in ("/query", "/ask"):
            q = (parse_qs(parsed.query).get("q") or [""])[0]
            if not q.strip():
                self._send(400, {"error": "q 파라미터가 비어 있습니다."})
                return
            self._send(200, answer_query(q))
            return
        self._send(404, {"error": "not found",
                         "endpoints": ["GET /health", "GET /query?q=", "POST /query"]})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path not in ("/query", "/ask"):
            self._send(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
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
        self._send(200, answer_query(q))

    def log_message(self, fmt, *args):
        # 기본 로거는 stderr 를 시끄럽게 만든다. 요청 라인만 간결하게.
        print(f"[{self.log_date_time_string()}] {fmt % args}")


def serve(host: str = "0.0.0.0", port: int = 8080) -> None:
    # 워밍업 — 첫 질의가 색인·매핑 로딩으로 느려지면 그 문항이 손해다.
    try:
        answer_query("워밍업")
        _STATS.update({"requests": 0, "errors": 0, "fallbacks": 0, "total_ms": 0})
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
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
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
