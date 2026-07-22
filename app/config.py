"""환경설정 로더.

.env 값이 따옴표로 감싸여 있는 경우가 있다. Mir_US_Stocks/.env 의 DART_API_KEY 가
`DART_API_KEY= "b4d8..."` 형태로 저장돼 있어, 그대로 읽으면 42자가 되고 DART 는
40자를 요구하므로 status 100(잘못된 인증키)로 전건 실패한다. 여기서 한 번만 벗긴다.
"""

from __future__ import annotations

import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
PROJECT_DIR = APP_DIR.parent                      # temp/Mirea_AI
WORKSPACE = PROJECT_DIR.parents[1]                # .../AI
DATA_DIR = PROJECT_DIR / "data"
CACHE_DIR = DATA_DIR / "cache"

# .env 탐색 순서: 프로젝트 로컬 → 워크스페이스 → Mir_US_Stocks(기존 DART 키 보유)
ENV_CANDIDATES = (
    PROJECT_DIR / ".env",
    WORKSPACE / ".env",
    WORKSPACE / "Mir_US_Stocks" / ".env",
)


def _dequote(value: str) -> str:
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("\"", "'"):
        v = v[1:-1]
    return v.strip()


def load_env() -> dict[str, str]:
    """.env 들을 순서대로 읽어 병합한다. 앞선 파일이 우선."""
    merged: dict[str, str] = {}
    for path in ENV_CANDIDATES:
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = path.read_text(encoding="cp949")
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, raw = line.split("=", 1)
            key = key.strip()
            if key and key not in merged:
                merged[key] = _dequote(raw)
    return merged


_ENV: dict[str, str] | None = None


def get(key: str, default: str = "") -> str:
    """환경변수 우선, 없으면 .env. 실제 프로세스 환경이 항상 이긴다."""
    global _ENV
    live = os.environ.get(key)
    if live:
        return _dequote(live)
    if _ENV is None:
        _ENV = load_env()
    return _ENV.get(key, default)


def require(key: str) -> str:
    value = get(key)
    if not value:
        raise SystemExit(
            f"[config] {key} 가 없다. .env 에 넣거나 환경변수로 지정할 것.\n"
            f"  탐색 경로: {', '.join(str(p) for p in ENV_CANDIDATES)}"
        )
    return value


def dart_key() -> str:
    key = require("DART_API_KEY")
    if len(key) != 40:
        raise SystemExit(
            f"[config] DART_API_KEY 길이가 {len(key)} 다 — DART 는 40자를 요구한다. "
            f"따옴표/공백이 섞였는지 확인할 것."
        )
    return key
