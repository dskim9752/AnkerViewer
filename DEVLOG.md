# DEVLOG — AnkerViewer

Anker SOLIX 배터리 정보를 주기적으로 SQLite에 로깅하고, 웹 대시보드에서 차트·통계로
모니터링하는 프로젝트의 제작 기록.

- **대상 기기**: Anker SOLIX **C300 DC (A1726)** 휴대용 파워스테이션 (SN `<device-sn>`)
- **스택**: Python · FastAPI · APScheduler · SQLite · Chart.js · Docker (macOS)
- **데이터 소스**: 비공식 라이브러리 [thomluther/anker-solix-api](https://github.com/thomluther/anker-solix-api) (Anker 클라우드 + MQTT)
- **작성일**: 2026-06-13

---

## 1. 목표와 결정

| 항목 | 결정 |
|---|---|
| 모니터링 대상 | Anker SOLIX C300 DC (A1726), 휴대용 파워스테이션(PPS) |
| 실행 환경 | macOS + Docker |
| 구현 방식 | 직접 코딩 (FastAPI 백엔드 + Chart.js 프런트) |
| 데이터 취득 | `anker-solix-api` (PPS는 **MQTT** 실시간 스트림으로 지원) |

> 데이터 취득 방식이 전체 아키텍처를 좌우하므로, 기기 종류를 먼저 확정했다.
> Anker Prime 보조배터리(BLE)·일반 USB 배터리(취득 불가)와 달리, SOLIX C300은
> 클라우드/MQTT로 잔량·전력·포트값을 읽을 수 있음을 조사로 확인.

---

## 2. 최종 아키텍처

```
┌─────────────── Docker 단일 컨테이너 ───────────────┐
│ collector (anker-solix-api)                        │
│   1) 로그인 (passport/login, 이메일+비번)          │
│   2) get_bind_devices()  → 기기 탐색(site 없는 계정)│
│   3) startMqttSession()  → MQTT 세션               │
│   4) message_poller()    → dt/.../# 구독 +         │
│                            0057 트리거 5초마다 재전송│
│        │ get_status() (로컬 캐시 읽기)              │
│        ▼                                            │
│ SQLite /data/anker.db                              │
│   battery_log(ts, soc, input_w, output_w, temp,    │
│               ports(JSON), raw_json) + WAL         │
│        ▲                                            │
│ FastAPI                                            │
│   /api/series /stats /port-series /device-status   │
│   /api/raw /status /devices                        │
│   + 정적 대시보드(Chart.js)                        │
└──────────────────────────────────────────────────────┘
         브라우저 http://localhost:8000
```

수집기와 웹서버가 **한 프로세스**(uvicorn + APScheduler lifespan)로 동작.
실시간값은 MQTT 폴러가 로컬 캐시에 쌓고, 폴링(기본 30~60초)은 그 캐시를 읽어
DB에 기록하므로 클라우드를 거의 호출하지 않는다.

---

## 3. 진행 로그 (문제 → 원인 → 해결)

모든 단계는 2026-06-13 진행. 굵게 표시한 두 번은 **멀티에이전트 진단 워크플로우**로 규명.

### 3.1 스캐폴딩
collector + FastAPI + SQLite + Chart.js + Dockerfile/compose + `.env` 1차 작성.
필드명이 모델마다 다를 수 있어 **원본 payload(`raw_json`) 통째 저장 + 후보 키 추출** 전략 채택.

### 3.2 계정 인증 방식
- **문제**: 구글 연동 계정으로 가능한가?
- **원인**: 라이브러리는 네이티브 **이메일+비밀번호 로그인만** 지원.
- **해결**: 계정에 비밀번호 설정(방법 A). (이후 3.6에서 "올바른 계정 사용"이 진짜 관건이었음이 드러남)

### 3.3 의존성 누락
- **문제**: `ModuleNotFoundError: aiofiles`, 이어서 `paho`.
- **원인**: git 설치 시 pyproject 선언 의존성이 따라오지 않음.
- **해결**: 라이브러리가 선언한 런타임 의존성 **5개 고정** —
  `aiohttp, aiofiles, cryptography, paho-mqtt, python-dotenv`.

### 3.4 (10000) on update_sites → MQTT 경로로 재작성
- **문제**: `(10000) Failed to request` at `get_site_list`.
- **원인**: **휴대용 PPS는 클라우드 "site"가 아님** → update_sites는 PPS 계정에서 정상 실패.
- **해결**: 수집기를 PPS 정식 흐름으로 재작성:
  `update_sites(비치명적)` → `get_bind_devices()` → `startMqttSession()` →
  `SolixMqttDevicePps` → `realtime_trigger()` → `get_status()`.
  포트 추출을 **평면 키(`usbc_1_power` 등)** 기반으로, 차트 다운샘플링·DB 마이그레이션 추가.

### 3.5 (10000) on **login** — 🔬 진단 워크플로우 #1
- **문제**: `POST /passport/login → {"code":10000,"msg":"Failed to request."}`. 이후 401은 토큰 부재의 후속 현상.
- **분석**(4갈래 병렬 리서치 + 소스 errors.py/apitypes.py/session.py 교차검증):
  - 10000은 **일반 거부**(비번 오류는 26108, 키 오류 26070, 레이트리밋 100053).
  - **KR→글로벌 서버 매핑은 정상** — 서버 문제 아님(배제).
  - 유력 가설: 소셜 출신 계정 / 요청 형태(app-version 헤더).
- **산출물**: 로그인 진단 프로브 [app/diag.py](app/diag.py).

### 3.6 계정 정정 → 로그인 성공
- **원인**: 사용자가 **잘못된 계정**을 쓰고 있었음. 올바른 계정은 이메일+비번 로그인 정상.
- **결과**: 로그인 성공. (구글 연동 계정도 비번이 제대로 있으면 동작)

### 3.7 discovered 0 device(s) → EU 서버
- **문제**: 로그인은 되는데 기기 0개.
- **원인**: 라이브러리는 `KR`을 글로벌(COM) 서버로 매핑하지만, **이 계정의 기기는 EU 서버 소속**.
  (diag 프로브로 양 서버 비교: COM=0, EU=1 → `<device-sn> / A1726`)
- **해결**: **`ANKER_COUNTRY=DE`** (EU 서버). 0개일 때 안내 로그도 추가.

### 3.8 SOC 288% 버그
- **문제**: 잔량이 288%로 표시.
- **원인**: `battery_capacity`("288" Wh, 용량)를 SOC로 오매핑.
- **해결**: `SOC_KEYS`에서 용량 계열 제거 → `["battery_soc","soc","bat_soc"]`.

### 3.9 값이 비어 있음 — 기기 오프라인
- **문제**: SOC/전력 `—`.
- **원인**: `wifi_online: false`, `mqtt_data: {}` — 기기가 클라우드 미접속이라 실시간값 없음.
- **해결**: 기기 깨우기(전원/WiFi). 대시보드에 **온라인/오프라인 배너** + `/api/device-status` 추가.

### 3.10 온라인인데 mqtt_data:{} — 🔬 진단 워크플로우 #2
- **문제**: `wifi_online:true`인데도 `get_status()`가 영영 빈 값.
- **분석**(라이브러리 MQTT 소스 정독: mqtt.py/apibase.py/mqtt_device.py):
  - `startMqttSession()`/`create_device()`/`realtime_trigger()` **어느 것도 토픽을 구독하지 않음**.
  - 구독 0 → on_message 미발생 → `device['mqtt_data']` 영영 `{}`.
  - 정식 경로는 **`session.message_poller(topics, trigger_devices)`** — 구독 + 5초마다 트리거 재전송.
    (따라 한 예제 `example_c1000x_mqtt_integration.py`가 이 단계를 빠뜨림)
- **해결**: 수집기에 **`message_poller()` 백그라운드 태스크** 도입.
  세션 객체 보관, `get_topic_prefix()`로 토픽 생성, 수동 트리거/재arm 제거,
  종료 시 poller cancel. 진단 로그 보강(`MQTT poller started`, `get_status(): N keys`).

---

## 4. 핵심 교훈 (이 기기 고유의 함정)

1. **C300은 site가 아니라 PPS** — REST(update_sites) 아니고 **MQTT** 경로.
2. **계정 기기가 EU 서버 소속** — 한국이라도 `ANKER_COUNTRY=DE`. (국가코드 = 물리 위치가 아니라 **서버 선택**)
3. **288은 용량(Wh)** — 잔량 아님.
4. **MQTT는 `message_poller`가 핵심** — 구독 + 트리거 재전송. 이게 없으면 `get_status()`는 영영 빈 값.
5. **휴대용 PPS는 온라인(WiFi)일 때만** 실시간이 흐르고, 때로 **앱을 한 번 열어야** 스트리밍이 시작됨.
   대기 중 절전을 위해 WiFi를 끊기도 하므로 **충전 중/사용 중**에 안정적.

---

## 5. 견고성 설계 원칙

- 원본 payload(`raw_json`) 통째 저장 → 키 매핑이 틀려도 **데이터 무손실**, 사후 보정 가능.
- 후보 키 리스트 + `_power` 자동 포트 추출 → 모델/펌웨어 차이 흡수.
- 단계별 try/except + **명확한 진단 로그** → 어디서 막혔는지 즉시 식별.
- 장기간 차트 **서버 다운샘플링**, DB **자동 마이그레이션**.
- import 경로/시그니처 변동 방어(여러 경로 시도).

---

## 6. 운영 메모

### 실행
```bash
cp .env.example .env          # ANKER_EMAIL/PASSWORD, ANKER_COUNTRY=DE
docker compose up -d --build
docker compose logs -f        # discovered N / MQTT poller started / get_status(): N keys
```

### 진단
```bash
docker compose exec ankerviewer python -m app.diag   # 서버별 기기 탐색
docker compose exec ankerviewer curl -s localhost:8000/api/raw   # 실제 키 확인
```

### DB 초기화
- 로그만 비우기: `docker compose exec ankerviewer python -c "import os,sqlite3; c=sqlite3.connect(os.environ.get('DB_PATH','/data/anker.db')); c.execute('DELETE FROM battery_log'); c.commit(); c.execute('VACUUM'); c.close()"`
- 완전 초기화: `docker compose down -v && docker compose up -d --build`

---

## 7. 현재 상태 / 남은 일

- ✅ 로그인 · EU 서버 · 기기 탐색 · 온라인 · 288 버그 · MQTT 구독 누락 — **전부 해결**
- 🔻 **확인 대기**: `message_poller` 적용 후 `get_status()`에 실시간 키가 채워지는지(재빌드 후 로그/`/api/raw`).
- 🔻 **최종 마무리**: 실데이터 확인 시 C300 DC의 실제 포트 키에 맞춰 `PORT_LABELS` ·
  입력/출력 합계 키(`IN_KEYS`/`OUT_KEYS`) 확정.

---

## 8. 파일 구성

| 파일 | 역할 |
|---|---|
| [app/main.py](app/main.py) | FastAPI + APScheduler 수집기, API 엔드포인트 |
| [app/anker_client.py](app/anker_client.py) | 라이브러리 래퍼(로그인·MQTT 폴러·필드 추출) |
| [app/db.py](app/db.py) | SQLite(WAL·다운샘플링·마이그레이션) |
| [app/static/index.html](app/static/index.html) | 대시보드(일별 충·방전 + SOC·전력·포트 차트, 드래그 구간분석, 오프라인 배너) |
| [app/diag.py](app/diag.py) | 로그인/서버/기기탐색 진단 프로브 |
| Dockerfile / docker-compose.yml | 컨테이너·볼륨(anker-data) |
| .env.example / README.md | 설정·사용법 |

> 비공식 라이브러리 의존. Anker 공식 제품 아님.

---

## 9. 대시보드 개선 — 일별 충·방전 차트 + 드래그 구간분석 (2026-06-14)

기존 대시보드(SOC·전력·포트 라인차트)에 **하루 단위 에너지 흐름**과 **구간 분석**을
추가하고, 다크 UI를 전반적으로 리디자인했다.

### 9.1 일별 충·방전(+/−) 막대차트
- **요구**: 하루 단위로 충전(+)·소모(−)량을 한눈에.
- **구현**: 전력(W) 샘플을 **시간 적분**해 일별 에너지(Wh)를 산출.
  - `db.query_daily_energy()` — **좌측 리만 합**(각 샘플 전력을 다음 샘플까지 유지),
    **180초 초과 갭은 건너뜀**(오프라인 구간을 가로질러 적분하지 않음),
    더 이른 샘플의 **로컬 날짜**(`ANKER_TIMEZONE`)에 귀속.
  - 충전 = `input_w` 적분, 방전 = `output_w` 적분.
  - 엔드포인트 `GET /api/daily?days=N&device=SN`.
  - 차트: 충전은 0 위(+, 초록), 방전은 0 아래(−, 주황)로 **스택 막대**.
- **타임존 함정**: `zoneinfo`는 slim 이미지/Windows에 tz DB가 없어 `Asia/Seoul`
  로드 실패 → `tzdata`를 requirements에 추가하고, 미지의 tz명은 UTC로 폴백.

### 9.2 드래그 구간 분석 툴팁
- **요구**: 차트를 드래그하면 그 사이 기간·정보를 툴팁으로.
- **구현**: Chart.js 커스텀 플러그인(`dragSelect`).
  - 차트 `events`에 `mousedown/mouseup`(+터치)을 추가(기본값엔 없음) →
    `afterEvent`로 드래그 추적, `afterDraw`로 선택 밴드 렌더.
  - 마우스업 시 픽셀→인덱스(`scale.getValueForPixel`) 변환 후 구간 집계.
  - 시계열 차트: 기간·지속·SOC 변화(Δ%p)·구간 충/방전량(Wh)·평균 입출력(W)·표본수.
  - 일별 차트: 날짜 범위·일수·총 충/방전·순변화(Wh).
  - 빈 곳 클릭 = 선택 해제, 새로고침 시 선택 초기화.

### 9.3 UI 리디자인
- 스티키 헤더(blur), 좌측 컬러바 카드(+오늘 충/방전 카드), 섹션 타이틀,
  고정 높이 차트 래퍼, 통일된 다크 팔레트·툴팁 스타일.

### 9.4 검증
- `query_daily_energy` 단위 테스트: 120W×1h=120Wh, 60W×1h=60Wh, 갭 스킵,
  전체기기 경로 — 통과.
- FastAPI `TestClient` 스모크: 전 엔드포인트 200, `/api/daily` 값
  (90W×5h=450Wh, 45W×8h=360Wh) 정확, `/`가 새 대시보드 서빙 확인.
