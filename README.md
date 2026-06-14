# AnkerViewer

Anker SOLIX **C300 DC (A1726)** 휴대용 파워스테이션의 상태(잔량·입출력 전력·온도)를
주기적으로 SQLite에 기록하고, 웹 대시보드에서 차트/통계로 모니터링합니다.

```
                      get_bind_devices (기기 탐색, 1회)
                            +
[수집기] --MQTT 실시간 스트림(3~5초)--> get_status() --> SQLite(/data) --> FastAPI + Chart.js
         --30초마다 로컬 캐시 읽어 기록-->
```

단일 컨테이너에서 **수집기 + 웹 서버**가 함께 돕니다.

> **C300 같은 휴대용 파워스테이션(PPS)은 "site"가 아니라서** `get_site_list`(update_sites)가
> `(10000) Failed to request`로 실패하는 게 정상입니다. 그래서 이 앱은 `get_bind_devices()`로
> 기기를 찾고 **MQTT 실시간 스트림**으로 SOC·전력·포트별 값을 받습니다. 실시간값은 로컬 캐시에
> 쌓이므로, 30초 폴링은 클라우드를 거의 호출하지 않는 가벼운 읽기입니다.

---

## 사전 준비

- **Docker Desktop for Mac** 설치 후 실행.
- Anker 계정에 **이메일 + 비밀번호**가 설정되어 있어야 함 (구글 연동만으로는 불가 — 비밀번호 설정 완료).
- 참고: 이 비공식 API는 계정 토큰을 사용합니다. 2025년 7월 이후 앱(3.10+)은 앱과 API 병행이
  가능하지만, 혹시 폰 앱이 로그아웃되면 앱에서 다시 로그인하면 됩니다.

## 실행 방법 (macOS + Docker)

```bash
cd ~/Desktop/AnkerViewer        # 프로젝트 폴더로 이동

cp .env.example .env            # 1) 환경파일 생성
#   .env 를 편집해 ANKER_EMAIL / ANKER_PASSWORD / ANKER_COUNTRY 입력

docker compose up -d --build    # 2) 빌드 + 백그라운드 실행

docker compose logs -f          # 3) 로그 확인 (polled N device(s) 가 보이면 성공)
```

브라우저에서 **http://localhost:8000** 접속.

### 자주 쓰는 명령

```bash
docker compose ps               # 상태 확인
docker compose logs -f          # 실시간 로그
docker compose restart          # 재시작
docker compose down             # 중지 (DB는 볼륨에 보존됨)
docker compose up -d --build    # 코드/설정 변경 후 재배포
```

데이터(SQLite)는 `anker-data` 볼륨에 보존됩니다. 완전 삭제하려면:
`docker compose down -v`

---

## API 엔드포인트

| 경로 | 설명 |
|---|---|
| `/` | 대시보드 |
| `/api/status` | 마지막 수집 성공/실패, 시각 |
| `/api/devices` | 기록된 기기 시리얼 목록 |
| `/api/series?hours=24&device=SN` | 시계열 데이터 |
| `/api/stats?hours=24` | 기간 통계(평균/최대/기록수) |
| `/api/raw` | 최신 원본 페이로드 (필드명 확인용, **기본 비활성** — `EXPOSE_RAW=true`) |

## 필드 매핑 다듬기 (중요)

모델/펌웨어마다 클라우드가 돌려주는 키 이름이 다를 수 있습니다. 첫 수집 성공 후
실제 키(잔량/전력 필드명)를 확인하려면 `.env`에 **`EXPOSE_RAW=true`** 를 넣고 재시작한 뒤
**http://localhost:8000/api/raw** 를 여세요. (이 엔드포인트는 계정 식별정보까지 노출하므로
기본 비활성이며, 확인이 끝나면 다시 `false`로 되돌리세요.) 원본은 항상 `raw_json` 컬럼에
통째로 저장되므로 데이터 유실은 없습니다.

추출 키가 안 맞으면 [app/anker_client.py](app/anker_client.py)의
`SOC_KEYS`, `IN_KEYS`, `OUT_KEYS`, `TEMP_KEYS`, `REMAIN_KEYS` 리스트에 실제 키를 추가한 뒤
`docker compose up -d --build` 로 재배포하면 됩니다.

### 포트별 차트

대시보드에 **포트별 전력 차트**가 있습니다. PPS 실시간 데이터는 포트별 값이
`usbc_1_power`, `usba_1_power`, `dc_input_power` 같은 **평면 키**로 옵니다. 수집기는 `_power`로
끝나는 모든 키를 자동으로 포트 라인으로 만들고, 보기 좋은 이름은
[app/anker_client.py](app/anker_client.py)의 `PORT_LABELS`로 매핑합니다(C300의 실제 키가 다르면
여기만 추가). 합계 키(`output_power` 등)는 `TOTAL_POWER_KEYS`로 제외합니다.

## 트러블슈팅

- **`(10000) Failed to request`만 계속 뜸**:
  - `update_sites`에서만 뜨고 그 뒤 `discovered N device(s)`가 보이면 → **정상**(PPS는 site가
    없어서 그렇습니다). 무시해도 됩니다.
  - `get_bind_devices`에서도 실패하면 → **로그인 거부**입니다. 앱에서 이메일+비밀번호 로그인이
    되는데도 라이브러리가 10000이면, **요청 형태(특히 비어있는 `app-version` 헤더)** 문제일 수
    있습니다. 아래 로그인 진단을 돌려 어떤 조합이 통과하는지 확인하세요:
    ```bash
    docker compose up -d --build
    docker compose exec ankerviewer python -m app.diag
    ```
    `A/B/C/D` 중 `✅ LOGIN OK`가 뜨는 줄을 보고 설정을 맞춥니다(B/C가 되면 그 `app-version`을
    수집기에 고정, D만 되면 계정이 EU 서버 소속).
- **기기는 찾았는데 SOC/전력이 `—`** (`get_status(): 0 realtime key(s)`가 계속): 실시간 데이터는
  **기기가 온라인(`wifi_online: true`)** 이고 **MQTT 폴러가 데이터 토픽을 구독 + 트리거를
  유지**할 때만 흐릅니다. 로그에서 `MQTT poller started`가 보이는지 확인하세요.
  - 폴러는 떴는데 계속 0개면 → 휴대용 PPS는 **앱이 한 번 열려야** 스트리밍이 시작되기도 합니다.
    Anker 앱을 잠깐 열어 실시간 화면을 보면 몇 초 내 값이 채워집니다(이후 폴러가 유지).
  - `MQTT unavailable -- factory import failed` 면 → 라이브러리 MQTT 모듈 문제(재빌드/버전 확인).
  - 키 이름이 다르면 `EXPOSE_RAW=true`로 `/api/raw` 확인 후 [app/anker_client.py](app/anker_client.py)의
    `*_KEYS` / `PORT_LABELS` 를 맞추세요.
- **`anker-solix-api` 설치 실패**: 빌드 시 git이 필요합니다(이미지에 포함됨). 네트워크 확인 후
  `docker compose build --no-cache` 재시도.
- **폰 앱이 로그아웃됨**: 앱(3.10+)이면 보통 병행 가능하지만, 끊기면 앱에서 다시 로그인하세요.

## 보안 / 배포 주의

- **대시보드·API에는 인증이 없습니다.** 특히 `/api/raw`(기본 비활성)는 `owner_user_id`·MAC·
  WiFi명 등 **계정 식별정보**를 노출합니다. 포트 8000을 **공개 인터넷에 직접 열지 마세요** —
  localhost/홈 LAN에서만 쓰거나, 외부 접근이 필요하면 인증을 갖춘 리버스 프록시 뒤에 두세요.
- 자격증명은 `.env`에만 두고 커밋하지 마세요(`.gitignore`로 제외됨). 수집 DB(`*.db`)도 커밋 금지.

## 면책 (Disclaimer)

- 이 프로젝트는 **Anker 공식 제품이 아니며**, 비공식 리버스 엔지니어링 라이브러리
  [thomluther/anker-solix-api](https://github.com/thomluther/anker-solix-api)에 의존합니다.
- 비공식 클라우드 API 사용은 **Anker 서비스 약관에 위배될 소지**가 있고, Anker의 변경으로
  언제든 동작이 멈출 수 있습니다. **사용에 따른 책임은 전적으로 사용자에게 있습니다.**
- 라이선스: [MIT](LICENSE). (의존 라이브러리는 빌드 시 설치되며 각자의 라이선스를 따릅니다.)
