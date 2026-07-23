# 데이터 소스 & 어댑터 교체 가이드

실무(증권사·운용사) 배포의 **최대 관문은 데이터 라이선스**다. 현재 데모는 무료/공개 소스로
동작하지만, 상용 배포 시 **라이선스 소스로 교체**해야 한다. 다행히 모든 외부 데이터는
어댑터 뒤에 격리돼 있어 **파일 하나씩만 갈아끼우면** 된다.

## 소스 현황

| 소스 | 파일(어댑터) | 현재(데모) | 라이선스 상태 | 실배포 교체 대상 |
|---|---|---|---|---|
| 공시 원문·정형 | `dart_client.py` | DART Open API | **공개·무료(사용 가능)** | 그대로 유지 가능 |
| 주가·지수 | `prices.py` | FinanceDataReader(EOD) | 재배포 라이선스 아님 | KRX 정보데이터시스템(정식계약)·연합인포맥스·Bloomberg |
| 뉴스 | `news.py` | 구글뉴스 RSS | 재배포 라이선스 아님 | 라이선스 뉴스 API(연합·언론사 계약) |
| 증권사 리포트 | `reports.py` | 네이버 리서치 스크래핑 | 라이선스 아님 | FnGuide/에프앤·와이즈리포트(정식계약) |

## 스위치(즉시 끄기)

라이선스 미확보 소스는 **환경변수로 즉시 비활성**한다(어댑터가 빈 결과를 정상 처리):

```
NEWS_ENABLED=0        # 구글뉴스 RSS 끔
REPORTS_ENABLED=0     # 네이버 리서치 스크래핑 끔
```

`GET /health` 의 `sources` 필드로 활성 상태를 확인할 수 있다.

## 교체 인터페이스(계약)

새 소스로 바꿀 때 아래 시그니처만 지키면 나머지 코드는 손대지 않는다.

### 주가 (`prices.py`)
```python
class PriceSource:                         # event_study.PriceSource 프로토콜
    def daily_returns(ticker, begin, end) -> dict[str, float]   # {날짜: 일수익률}
    def market_returns(begin, end)        -> dict[str, float]
def snapshot(ticker) -> dict | None        # {last, changePct, series[{d,c}], hi, lo, volume, market, asOf}
def market_daily_returns(ticker, begin, end) -> dict[str, float]
```

### 뉴스 (`news.py`)
```python
def company_news(name, *, limit=6, days=21) -> list[dict]   # [{title, source, date, url}]
```

### 리포트 (`reports.py`)
```python
def company_reports(ticker, *, limit=5) -> list[dict]       # [{title, broker, date, url}]
```

## 원칙

- 어댑터는 **실패 시 빈 결과**를 돌려주고 서비스를 막지 않는다(그 사실은 UI/응답에 표시).
- **빈 결과는 캐시하지 않는다**(일시적 장애가 세션 내내 물리지 않게).
- 소스 교체는 이 파일들만 수정하면 되고, `overview.py`·`event_study.py`·`car_index.py` 는
  소스를 모른다(의존성 역전).
