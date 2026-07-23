"""평가용 API 서버 회귀 테스트.

예선은 심사 측이 우리 서버를 때려 채점한다. 그래서 정확도만큼 **죽지 않는 것**을 검사한다:

- 빈 질의·깨진 JSON·이상한 인코딩에도 5xx 를 내지 않는가
- 알 수 없는 경로에 404 를 주되 사용법을 알려주는가
- 응답에 채점이 의존하는 필드(answer/citations/refused/...)가 항상 있는가
- 동시 요청에서 SQLite 가 터지지 않는가 (스레드마다 커넥션이 필요하다)

    py -X utf8 eval/test_server.py
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import server as srv  # noqa: E402

# 고정 포트는 스테일 서버(이전 실행 잔재)가 요청을 가로채 낡은 코드를 채점하는 사고를
# 만든다(실제로 있었다). OS 가 주는 임시 포트를 받아 BASE 를 그때 정한다.
BASE = ""
REQUIRED_FIELDS = ("answer", "citations", "refused", "clarifying", "noRecords", "latencyMs")


def _post(path: str, body: bytes, ctype: str = "application/json") -> tuple[int, dict]:
    req = urllib.request.Request(BASE + path, data=body,
                                 headers={"Content-Type": ctype}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        except Exception:
            return e.code, {}


def _get(path: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(BASE + path, timeout=30) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        except Exception:
            return e.code, {}


def main() -> int:
    global BASE
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    BASE = f"http://127.0.0.1:{httpd.server_address[1]}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    time.sleep(0.5)

    failures = 0

    def check(name: str, ok: bool, detail: str = ""):
        nonlocal failures
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
        if not ok:
            failures += 1

    # 1) health
    code, data = _get("/health")
    check("health 200", code == 200 and "status" in data, f"code={code}")

    # 2) 정상 질의 — 필수 필드가 모두 있는가
    code, data = _post("/query", json.dumps(
        {"query": "다보링크가 2026년 7월에 발행한 전환사채 조건 알려줘"}).encode("utf-8"))
    missing = [f for f in REQUIRED_FIELDS if f not in data]
    check("정상 질의 필수 필드", code == 200 and not missing, f"누락 {missing}")

    # 3) 빈 질의 → 400 이되 5xx 는 아니어야 한다
    code, _ = _post("/query", json.dumps({"query": "  "}).encode("utf-8"))
    check("빈 질의 4xx", 400 <= code < 500, f"code={code}")

    # 4) 깨진 JSON → 5xx 금지
    code, data = _post("/query", b"{not json")
    check("깨진 JSON 4xx + 힌트", 400 <= code < 500 and "hint" in data, f"code={code}")

    # 5) cp949 로 인코딩된 본문도 받아준다
    body = json.dumps({"query": "삼성전자 자기주식 취득 공시 보여줘"},
                      ensure_ascii=False).encode("cp949")
    code, data = _post("/query", body, "application/json; charset=cp949")
    check("cp949 본문 수용", code == 200 and "answer" in data, f"code={code}")

    # 6) 알 수 없는 경로 → 404 + 사용법
    code, data = _get("/nope")
    check("404 + endpoints 안내", code == 404 and "endpoints" in data, f"code={code}")

    # 7) 예측 요구는 거절 플래그가 서야 한다
    code, data = _post("/query", json.dumps(
        {"query": "다보링크 주가가 다음 주에 오를까?"}).encode("utf-8"))
    check("예측 요구 거절 플래그", code == 200 and data.get("refused") is True)

    # 8) 동시 요청 — SQLite 커넥션이 스레드 간에 새면 여기서 터진다
    results: list[int] = []
    def hit():
        c, _ = _post("/query", json.dumps({"query": "최근 리픽싱 CB 평균 희석률은?"}).encode("utf-8"))
        results.append(c)
    threads = [threading.Thread(target=hit) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    check("동시 요청 6건 모두 200", results and all(c == 200 for c in results), f"{results}")

    # 9) 하드 타임아웃 가드 — 예산을 초과하면 200 으로 정직한 시간초과 응답을 돌려준다
    #    (서버가 무한 대기하지 않는다). 실제 질의는 캐시가 데워지면 1ms 안에 끝나
    #    발동이 시점 의존적이므로, 느린 응답 함수를 주입해 결정적으로 발동시킨다.
    import render as render_mod
    saved = srv.HARD_TIMEOUT_MS
    saved_answer = render_mod.answer
    srv.HARD_TIMEOUT_MS = 50
    render_mod.answer = lambda q: (time.sleep(2), saved_answer(q))[1]
    try:
        code, data = _post("/query", json.dumps(
            {"query": "삼성전자 최근 자기주식 취득 공시 보여줘"}).encode("utf-8"))
        check("하드 타임아웃 시 200 + timedOut",
              code == 200 and data.get("timedOut") is True
              and data.get("backend") == "timeout", f"code={code} {data.get('backend')}")
    finally:
        srv.HARD_TIMEOUT_MS = saved
        render_mod.answer = saved_answer

    httpd.shutdown()
    print(f"\n{9 - failures}/9 통과")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
