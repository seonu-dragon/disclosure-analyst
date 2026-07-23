"""LLM 어댑터.

대회 규정: **생성 모델은 네이버클라우드 HyperCLOVA X 계열로 제한. 위반 시 평가 제외.**
임베딩·재랭커 등 그 외 영역은 제한 없음.

그래서 백엔드를 인터페이스 뒤로 숨기되, **기본값은 처음부터 HCX** 로 둔다.
"다른 모델로 개발하고 막판에 교체" 는 하지 않는다 — 구조화 출력 준수율과 프롬프트
반응이 모델마다 달라, 마감 직전에 추출 정확도가 무너지면 복구할 시간이 없다.
교체 비용만 낮춰두고 개발은 HCX 위에서 한다.

`stub` 백엔드는 HCX 키를 받기 전(설명회 08.06 이전) 파이프라인 배선을 확인하기 위한
것이지 개발용 대체 모델이 아니다. 실제 응답 품질 판단에 쓰면 안 된다.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol

import config


@dataclass
class Message:
    role: str          # system | user | assistant
    content: str


@dataclass
class Completion:
    text: str
    backend: str
    raw: dict | None = None
    latency_ms: int = 0


class LLM(Protocol):
    name: str
    compliant: bool    # 대회 규정(HCX 계열) 준수 백엔드인가 — 문자열 매칭 대신 이 속성으로 판별

    def complete(self, messages: list[Message], **kw) -> Completion: ...


# --------------------------------------------------------------------- HyperCLOVA X

@dataclass
class HyperClovaX:
    """네이버클라우드 HyperCLOVA X.

    엔드포인트·모델명은 계정 발급 후 확정한다(08.06 설명회 확인 항목).
    현재 값은 공개 문서 기준의 기본형이며, 키 수령 즉시 `smoke_test()` 로 검증할 것.
    """

    model: str = "HCX-005"
    api_key: str = field(default_factory=lambda: config.get("CLOVASTUDIO_API_KEY"))
    host: str = "https://clovastudio.stream.ntruss.com"
    timeout: int = 60
    max_retries: int = 3
    name: str = "hyperclova-x"
    compliant: bool = True

    def _endpoint(self) -> str:
        # 발급 키 유형에 따라 경로가 갈린다(테스트앱 /testapp, 서비스앱 /serviceapp,
        # 최신 v3 는 접두 없이 /v3). 키 수령 후 smoke_test 로 확정하고, 코드 수정 없이
        # .env 로 바꿀 수 있게 열어 둔다. CLOVASTUDIO_ENDPOINT 는 전체 URL 오버라이드.
        override = config.get("CLOVASTUDIO_ENDPOINT")
        if override:
            return override
        prefix = (config.get("CLOVASTUDIO_APP_TYPE") or "testapp").strip("/")
        prefix = "" if prefix in ("none", "-") else f"/{prefix}"
        return f"{self.host}{prefix}/v3/chat-completions/{self.model}"

    @staticmethod
    def _parse_body(body: str) -> dict:
        """JSON 우선, 실패 시 SSE(data: {...}) 방어 파싱.

        엔드포인트 호스트가 스트리밍 계열이라 Accept 협상이 어긋나면 SSE 로 올 수 있다.
        그 경우 마지막 result 이벤트의 본문을 취한다.
        """
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            pass
        merged: dict = {}
        text_parts: list[str] = []
        for line in body.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            chunk = line[5:].strip()
            if not chunk or chunk == "[DONE]":
                continue
            try:
                evt = json.loads(chunk)
            except json.JSONDecodeError:
                continue
            msg = (evt.get("message") or evt.get("result", {}).get("message") or {})
            if isinstance(msg.get("content"), str):
                text_parts.append(msg["content"])
            merged = evt
        if text_parts:
            merged.setdefault("result", {}).setdefault("message", {})["content"] = "".join(text_parts)
        if merged:
            return merged
        raise RuntimeError(f"HCX 응답을 JSON/SSE 로 해석하지 못했다: {body[:200]!r}")

    def complete(self, messages: list[Message], temperature: float = 0.2,
                 max_tokens: int = 2048, **kw) -> Completion:
        if not self.api_key:
            raise RuntimeError(
                "CLOVASTUDIO_API_KEY 가 없다. 네이버클라우드 콘솔에서 발급 후 .env 에 넣을 것."
            )
        # HCX 는 temperature 0 을 거부하는 버전이 있다(0 초과 요구). 0.0 요청은
        # 의미상 '최대 결정성' 이므로 최솟값으로 클램프한다.
        payload = {
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": max(temperature, 0.01),
            "maxTokens": max_tokens,
            **kw,
        }
        req = urllib.request.Request(
            self._endpoint(),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",   # 없으면 스트리밍 호스트가 SSE 로 답할 수 있다
            },
        )

        last_error: Exception | None = None
        for attempt in range(self.max_retries):
            started = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = self._parse_body(resp.read().decode("utf-8"))
                text = (
                    data.get("result", {}).get("message", {}).get("content")
                    or data.get("result", {}).get("outputText")
                    or ""
                )
                return Completion(
                    text=text,
                    backend=self.name,
                    raw=data,
                    latency_ms=int((time.monotonic() - started) * 1000),
                )
            except urllib.error.HTTPError as exc:
                # 4xx 는 재시도해도 같다. 5xx·429 만 물러섰다 다시.
                if exc.code < 500 and exc.code != 429:
                    body = exc.read().decode("utf-8", "replace")[:400]
                    raise RuntimeError(f"HCX {exc.code}: {body}") from exc
                last_error = exc
            except Exception as exc:
                last_error = exc
            time.sleep(1.5 * (attempt + 1))

        raise RuntimeError(f"HCX 호출 {self.max_retries}회 실패: {last_error}")


# --------------------------------------------------------------------- 임시 백엔드

@dataclass
class Gemini:
    """**임시** 백엔드. HCX 키 수령(08.06 설명회 이후) 전까지만 쓴다.

    제출물의 생성 모델은 HyperCLOVA X 여야 하고 위반 시 평가 제외다. 이건 개발 중
    아키텍처를 검증하기 위한 대역이며, **여기서 나온 정확도 수치는 기술제안서에 쓸 수 없다** —
    HCX 로 전부 재측정해야 한다.

    교체를 기계적으로 만들기 위한 규칙:
    - 프롬프트를 이 모델에 맞춰 튜닝하지 않는다(모델 고유 표현·few-shot 최적화 금지).
    - 모델별 기능(Gemini 전용 파라미터)을 파이프라인에 새기지 않는다.
    - 호출은 반드시 이 어댑터를 통한다.
    """

    # 이 키는 다른 작업(블로그 생성 등)과 공유된다 → 특정 모델의 무료 쿼터가 이미 소진돼
    # 있을 수 있다. 실측 2026-07-18: 2.0 계열 429, 2.5-flash-lite 정상.
    # 그래서 단일 모델이 아니라 **폴백 체인**으로 둔다.
    models: tuple[str, ...] = ("gemini-2.5-flash-lite", "gemini-2.5-flash",
                               "gemini-2.0-flash", "gemini-flash-latest")
    api_key: str = field(default_factory=lambda: config.get("GEMINI_API_KEY"))
    timeout: int = 60
    max_retries: int = 2
    name: str = "gemini(임시)"
    compliant: bool = False

    def _endpoint(self, model: str) -> str:
        return (f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent?key={self.api_key}")

    def complete(self, messages: list[Message], temperature: float = 0.2,
                 max_tokens: int = 2048, **kw) -> Completion:
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY 가 없다.")

        # system 역할을 별도 필드로 분리한다(HCX 는 messages 안에 두므로 어댑터가 흡수).
        system_parts = [m.content for m in messages if m.role == "system"]
        contents = [
            {"role": "model" if m.role == "assistant" else "user",
             "parts": [{"text": m.content}]}
            for m in messages if m.role != "system"
        ]
        payload: dict = {
            "contents": contents,
            "generationConfig": {"temperature": temperature,
                                 "maxOutputTokens": max_tokens},
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}

        last_error: Exception | None = None
        for model in self.models:
            for attempt in range(self.max_retries):
                started = time.monotonic()
                req = urllib.request.Request(
                    self._endpoint(model),
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                try:
                    with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    text = ""
                    for cand in data.get("candidates", []):
                        for part in cand.get("content", {}).get("parts", []):
                            text += part.get("text", "")
                    return Completion(text=text, backend=f"{self.name}:{model}", raw=data,
                                      latency_ms=int((time.monotonic() - started) * 1000))
                except urllib.error.HTTPError as exc:
                    body = exc.read().decode("utf-8", "replace")[:200]
                    last_error = RuntimeError(f"{model} {exc.code}: {body}")
                    if exc.code == 429:
                        break                      # 쿼터 소진 — 재시도 말고 다음 모델로
                    if exc.code < 500:
                        raise last_error from exc
                except Exception as exc:
                    last_error = exc
                time.sleep(1.0 * (attempt + 1))

        raise RuntimeError(f"Gemini 전 모델 실패: {last_error}")


# --------------------------------------------------------------------- 배선 확인용

@dataclass
class Stub:
    """HCX 키 수령 전 배선 확인 전용. 품질 평가에 쓰지 말 것."""

    name: str = "stub"
    compliant: bool = False

    def complete(self, messages: list[Message], **kw) -> Completion:
        last = messages[-1].content if messages else ""
        return Completion(
            text=json.dumps({"_stub": True, "echo": last[:200]}, ensure_ascii=False),
            backend=self.name,
        )


def get_llm(backend: str | None = None) -> LLM:
    """백엔드 선택. **제출 시에는 반드시 HCX 여야 한다.**

    우선순위: 명시 인자 > LLM_BACKEND 환경변수 > HCX 키 있으면 HCX > Gemini(임시) > stub.
    HCX 가 아닌 백엔드로 떨어질 때는 매번 경고를 찍는다 — 조용히 임시 모델로 측정하다가
    그 수치를 제출물에 쓰는 사고를 막기 위해서다.
    """
    backend = (backend or config.get("LLM_BACKEND") or "auto").lower()

    if backend == "stub":
        return Stub()
    if backend in ("gemini", "temp"):
        llm = Gemini()
        if llm.api_key:
            print("[llm] [경고] 임시 백엔드(Gemini) 사용 중 — 이 결과는 제출·수치 근거로 쓸 수 없다.")
            return llm
        print("[llm] GEMINI_API_KEY 없음 → stub")
        return Stub()
    if backend == "hcx":
        # 명시적으로 HCX 를 요구했는데 키가 없으면 조용한 강등 대신 즉시 실패한다.
        # 제출 환경은 LLM_BACKEND=hcx 로 고정해 키 누락이 하드 에러가 되게 한다.
        hcx = HyperClovaX()
        if not hcx.api_key:
            raise SystemExit(
                "[llm] LLM_BACKEND=hcx 인데 CLOVASTUDIO_API_KEY 가 없다. "
                "키를 .env 에 넣거나 백엔드를 바꿔라 — 조용한 임시 백엔드 강등은 실격 사유다."
            )
        return hcx

    # auto
    hcx = HyperClovaX()
    if hcx.api_key:
        return hcx
    gem = Gemini()
    if gem.api_key:
        print("[llm] [경고] CLOVASTUDIO_API_KEY 없음 → 임시로 Gemini 사용. "
              "제출 전 반드시 HCX 로 전환하고 정확도를 재측정할 것.")
        return gem
    print("[llm] 경고: 사용 가능한 모델 키가 없다 — stub 으로 대체한다. "
          "이 상태의 응답은 품질 근거가 될 수 없다.")
    return Stub()


# --------------------------------------------------------------------- 구조화 출력

JSON_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def _extract_json(raw: str) -> dict | None:
    """응답에서 JSON 객체 하나를 뽑는다.

    탐욕적 `\\{.*\\}` 는 모델이 중괄호 포함 설명·복수 블록을 붙이면 오매칭한다.
    순서: ① 전체가 JSON ② ```json 펜스 안 ③ 첫 '{' 부터 중괄호 짝 맞춰 스캔.
    """
    raw = raw.strip()
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    m = JSON_FENCE.search(raw)
    if m:
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    start = raw.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(raw)):
            ch = raw[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(raw[start:i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        break
        start = raw.find("{", start + 1)
    return None


def complete_json(llm: LLM, messages: list[Message], *, retries: int = 2, **kw) -> dict:
    """JSON 응답을 강제한다.

    모델이 ```json 펜스나 설명 문장을 붙여 오는 경우가 흔해, 균형 스캔으로 뽑아낸다.
    실패하면 파싱 오류를 그대로 되먹여 한 번 더 시킨다 — 이 재시도 루프의 성공률이
    모델마다 다르고, 그래서 '막판 모델 교체'가 위험하다.
    """
    convo = list(messages)
    for attempt in range(retries + 1):
        out = llm.complete(convo, **kw)
        raw = out.text.strip()
        obj = _extract_json(raw)
        if obj is not None:
            return obj
        error = "JSON 객체를 찾지 못했다"
        if attempt < retries:
            convo = convo + [
                Message("assistant", raw[:1000]),
                Message("user", f"위 응답이 JSON 으로 파싱되지 않았다({error}). "
                                f"설명 없이 순수 JSON 객체만 다시 출력하라."),
            ]
    raise ValueError(f"JSON 파싱 실패(재시도 {retries}회 소진): {raw[:300]}")


def smoke_test(backend: str | None = None) -> None:
    """키 수령 직후 제일 먼저 돌릴 것. 구조화 출력이 되는지가 아키텍처 전제다."""
    llm = get_llm(backend)
    print(f"[llm] backend={llm.name}")
    out = llm.complete([Message("user", "'준비 완료' 라고만 답하라.")])
    print(f"  기본 응답: {out.text[:100]!r} ({out.latency_ms}ms)")
    data = complete_json(llm, [
        Message("system", "너는 JSON 만 출력한다."),
        Message("user", '{"company":..., "amount":...} 형식으로 '
                        '"다보링크가 30억원 규모 전환사채를 발행했다" 를 구조화하라.'),
    ])
    print(f"  구조화 출력: {data}")


if __name__ == "__main__":
    smoke_test()
