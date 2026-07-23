# Disclosure Analyst — 평가용 API 규격

예선 제출물 3종 중 하나(**동작하는 평가용 API 서버**). 심사 측이 비공개 질의를 던져 응답을
자동 채점하는 구조를 전제로 설계했다. 규격(엔드포인트·인증·지연 제한)은 08.06 설명회에서
확정되면 맞춘다 — 질의 처리(`answer_query`)와 HTTP 표현이 분리돼 있어 교체가 쉽다.

## 실행

```
py -X utf8 server.py --host 0.0.0.0 --port 8765   # 포트는 08.06 규격 확정 시 조정
```

의존성 없음(표준 라이브러리 `http.server`). CORS 허용. 워밍업 후 서비스 시작.

## 엔드포인트

### `POST /query`  ·  `POST /ask`
요청 (UTF-8 JSON; `q` 도 허용):
```json
{ "query": "다보링크가 2026년 7월에 발행한 전환사채 조건 알려줘" }
```
응답 (200):
```json
{
  "answer": "…자연어 답변(결정적 렌더러, LLM 없이도 생성)…",
  "citations": ["https://dart.fss.or.kr/dsaf001/main.do?rcpNo=…"],
  "sources":   ["다보링크 전환사채권발행결정 (2026-07-16) https://…"],
  "backend": "deterministic | hcx | timeout | error",
  "refused": false,        // 범위 밖(예측 등) 거절
  "clarifying": false,     // 되묻는 중(회사 미특정 등)
  "noRecords": false,      // 조회는 됐고 결과 0건(진짜 부재)
  "latencyMs": 27,
  "warnings": [],          // 지연 예산 초과 등
  "brief": { "type": "overview | redflags | insider | compare", … },  // 리치 뷰(있을 때만)
  "disclaimer": "…투자자문 아님 고지…"
}
```

`backend` 는 결정적 렌더러가 기본값이다. `USE_LLM=1` 이고 규정 준수(HCX) 백엔드가 살아
있으면 문장 다듬기가 적용돼 `hcx` 가 되고, LLM 실패 시 결정적 답으로 폴백된다(원본에 없던
수치가 생기면 다듬기 결과를 폐기하는 반환각 검증 포함). 비준수 백엔드(Gemini 등)로는
생성 경로를 태우지 않는다.

**4xx**: 빈 질의·해석 불가 본문·과대 본문(1MB 초과)은 400 + 원인/힌트 JSON 으로 응답한다
(5xx 는 어떤 경우에도 내지 않는다 — 내부 예외는 200 + 정직한 "답할 수 없음").

### `GET /query?q=…`
`POST /query` 와 동일 응답. 브라우저·간편 테스트용. percent-encoding 없이 온 원시 UTF-8
바이트(라틴-1 오해석)도 복구를 시도한다.

### `GET /health`  ·  `GET /healthz`
가동·데이터·소스·감사 현황:
```json
{ "status":"ok|degraded", "index":{…}, "llm":"…", "sources":{…}, "audit":{…}, "disclaimer":"…" }
```
※ `degraded` 는 임시 백엔드(비-HCX) 경고. 제출 전 HCX 전환 필수.

### `GET /`  ·  `GET /audit`
`/` = 테스트 콘솔(ui.html). `/audit` = 오늘자 감사 로그 요약.

## 설계 계약(채점 견고성)

- **타임아웃 = 0점**을 막는다: 하드 예산(기본 25s, `HARD_TIMEOUT_MS`)을 넘기면 워커를 버리고
  정직한 시간초과 응답을 즉시 돌려준다. LLM 이 죽어도 결정적 렌더러로 답이 나간다(폴백=점수).
- **500 을 던지지 않는다**: 예외도 정직한 "답할 수 없음"으로 200 응답.
- **인코딩 관대**: UTF-8/CP949/EUC-KR 등 다중 디코딩(한국어 질의 인코딩 사고 방지).
- **부재는 1급 결과**: 조회 성공·0건은 `noRecords=true`(환각 방지).
- **모든 사실에 근거**: `citations` 없이 나가는 수치가 없도록 설계(하네스 `must_cite`).
- **감사 로그**: 모든 질의·응답을 `data/audit/audit-YYYY-MM-DD.jsonl` 에 append-only 기록.

## 정확도·방법론

- 정형 이벤트(경로 A)는 **DART 정형필드**라 LLM 미통과 → 환각 불가. 충전율은
  `eval/accuracy_report.py` 로 측정(예: 전환사채 핵심 19필드 대부분 90%+).
- 주가 반응(CAR)은 **시장조정 초과수익률·look-ahead 대비 D0/D+1·혼재 이벤트 표시** 3종
  방법론. 크로스섹션 CAR 은 t검정 유의성 포함.
