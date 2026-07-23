"""감사 로그 — 컴플라이언스 사후검토용. **누가·언제·무엇을 물었고 무엇을 답했나**를 남긴다.

증권사·운용사 배포의 필수 관문. 규제기관·감사가 "이 답변의 근거와 이력"을 요구할 때 제시할
수 있어야 한다. **append-only JSONL**(하루 1파일)로 쌓아 사실상 WORM 에 가깝게 둔다.

민감정보는 질의·응답 텍스트뿐이고 PII 는 없지만, 실배포 시엔 접근통제·보존기간·암호화가
필요하다(여기선 파일 기반 기록까지). 로깅 실패가 서비스를 막지 않도록 예외는 삼킨다 —
단, 실패 자체를 stderr 로 남긴다(조용한 유실 금지).
"""

from __future__ import annotations

import hashlib
import json
import threading
import traceback
from datetime import datetime, timezone

import config

AUDIT_DIR = config.DATA_DIR / "audit"
_LOCK = threading.Lock()
_MAX_ANSWER = 8000            # 비정상적으로 큰 응답은 잘라 보관(해시는 원본 기준)


def record(query: str, response: dict, *, remote: str = "", path: str = "") -> None:
    """질의 1건을 감사 로그에 남긴다. 실패해도 서비스는 계속된다."""
    try:
        answer = str(response.get("answer", ""))
        cites = list(response.get("citations", []) or [])
        now = datetime.now(timezone.utc)
        rec = {
            "ts": now.isoformat(timespec="seconds"),
            "remote": remote,
            "endpoint": path,
            "query": str(query)[:2000],
            "backend": response.get("backend"),
            "latencyMs": response.get("latencyMs"),
            "refused": bool(response.get("refused")),
            "clarifying": bool(response.get("clarifying")),
            "noRecords": bool(response.get("noRecords")),
            "timedOut": bool(response.get("timedOut")),
            "error": response.get("error"),
            "briefType": (response.get("brief") or {}).get("type"),
            "citationCount": len(cites),
            "citations": cites[:30],
            "answerHash": hashlib.sha256(answer.encode("utf-8")).hexdigest(),
            "answerLen": len(answer),
            "answer": answer[:_MAX_ANSWER],
        }
        AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        fpath = AUDIT_DIR / f"audit-{now.strftime('%Y-%m-%d')}.jsonl"
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with _LOCK:
            with open(fpath, "a", encoding="utf-8") as fh:
                fh.write(line)
    except Exception:
        traceback.print_exc()          # 조용히 유실하지 않는다


def stats() -> dict:
    """오늘자 감사 로그 요약(운영 점검용)."""
    now = datetime.now(timezone.utc)
    fpath = AUDIT_DIR / f"audit-{now.strftime('%Y-%m-%d')}.jsonl"
    if not fpath.exists():
        return {"today": now.strftime("%Y-%m-%d"), "records": 0}
    n = refused = errors = 0
    try:
        with open(fpath, encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                n += 1
                try:
                    r = json.loads(line)
                    refused += 1 if r.get("refused") else 0
                    errors += 1 if r.get("error") else 0
                except Exception:
                    pass
    except Exception:
        pass
    # 파일명만 노출한다 — 절대경로는 /audit 엔드포인트를 통해 서버 디렉터리 구조를
    # 외부에 알려주는 정보 누설이 된다.
    return {"today": now.strftime("%Y-%m-%d"), "records": n,
            "refused": refused, "errors": errors, "file": fpath.name}


if __name__ == "__main__":
    record("테스트 질의", {"answer": "테스트 응답", "backend": "deterministic",
                        "citations": []}, remote="127.0.0.1", path="/query")
    print(json.dumps(stats(), ensure_ascii=False, indent=2))
