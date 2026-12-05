# GCP 24시간 가동 가이드

PC를 꺼도 매매 엔진(`quant_scheduler.py`)과 API 서버(`api_server.py`)가 구글 클라우드 VM에서 계속 돌도록 설정하는 방법입니다.
두 프로그램은 systemd 서비스로 등록되어, 오류로 죽거나 VM이 재부팅돼도 10초 후 자동으로 다시 켜집니다.

## 1. VM 만들기 (GCP 콘솔)

[Compute Engine → VM 인스턴스 → 인스턴스 만들기](https://console.cloud.google.com/compute/instancesAdd)

| 항목 | 권장값 | 이유 |
|---|---|---|
| 리전 | `asia-northeast3` (서울) | 키움 API 서버가 한국에 있어 주문 지연이 가장 짧음 |
| 머신 유형 | `e2-small` (2 vCPU 공유, 2GB) | pandas·yfinance 사용 시 1GB(e2-micro)는 메모리 부족 위험 |
| 부팅 디스크 | Ubuntu 24.04 LTS, 20GB | |
| 방화벽 | HTTP/HTTPS 허용 **체크하지 않음** | 외부에 포트를 열 필요 없음 (SSH만 사용) |

> 비용: 서울 e2-small 상시 가동 시 대략 월 $15~20 수준입니다. 정확한 금액은 콘솔의 예상 비용을 확인하세요.

## 2. 고정 IP 예약 + 키움에 IP 등록

VM의 외부 IP는 기본적으로 재시작 시 바뀔 수 있습니다. 키움 REST API는 허용 IP 기반이라 IP가 바뀌면 인증이 실패합니다.

1. [VPC 네트워크 → IP 주소](https://console.cloud.google.com/networking/addresses/list)에서 VM의 외부 IP를 **고정(Static)으로 승격**
2. 키움 REST API 관리 페이지에서 이 IP를 **허용 IP로 등록**

## 3. 서버에 코드와 환경변수 올리기

로컬 PC에 [gcloud CLI](https://cloud.google.com/sdk/docs/install)를 설치한 뒤 (`<VM이름>`은 1단계에서 만든 이름):

```bash
gcloud compute ssh <VM이름> --zone asia-northeast3-a --command "git clone https://github.com/ConverseDDULULU/quant_system.git"
```

```bash
gcloud compute scp config/.env <VM이름>:~/quant_system/config/.env --zone asia-northeast3-a
```

`config/.env`는 git에 올라가지 않으므로 반드시 이렇게 직접 복사해야 합니다.
기존 매매 기록(`data/` 폴더)도 이어서 쓰려면 같은 방식으로 복사하세요:

```bash
gcloud compute scp --recurse data <VM이름>:~/quant_system/ --zone asia-northeast3-a
```

## 4. 설치 실행

```bash
gcloud compute ssh <VM이름> --zone asia-northeast3-a --command "cd quant_system && bash deploy/setup_server.sh"
```

끝에 `Active: active (running)`이 두 줄 나오면 성공입니다.

## 5. 일상 운영

| 하고 싶은 것 | 명령 (VM에 SSH 접속 후) |
|---|---|
| 매매 엔진 실시간 로그 | `journalctl -u quant-scheduler -f` |
| API 서버 로그 | `journalctl -u quant-api -f` |
| 상태 확인 | `systemctl status quant-scheduler quant-api` |
| 코드 업데이트 반영 | `cd quant_system && bash deploy/update.sh` |
| 매매 긴급 중지 | `sudo systemctl stop quant-scheduler` |
| 다시 시작 | `sudo systemctl start quant-scheduler` |
| 매매 쉬기 (재부팅·`update.sh`에도 안 켜짐) | `sudo systemctl disable --now quant-scheduler claude-review.timer` |
| 쉬던 매매 다시 켜기 | `sudo systemctl enable --now quant-scheduler claude-review.timer` |

> 쉬기 전에 보유 종목이 없는지 확인해요. 엔진이 꺼져 있으면 손절·익절 점검도 하지 않아요.

## 6. 대시보드를 로컬에서 보기

API 서버는 보안을 위해 VM 내부(127.0.0.1:8000)에서만 열려 있습니다. SSH 터널을 열어두면 로컬 대시보드가 그대로 동작합니다:

```bash
gcloud compute ssh <VM이름> --zone asia-northeast3-a -- -L 8000:localhost:8000
```

이 창을 켜둔 채로 로컬에서 `frontend` 폴더의 `npm run dev`를 실행하면 됩니다.

## 7. 장마감 Claude 분석 자동 실행 (PC 없이)

평일 뉴욕 17:30(장마감 1시간 30분 뒤)에 서버가 Claude Code를 실행해 그날 매매를 분석하고, 익절·손절 수치와 매수 조건을 조정해 반영한 뒤 디스코드로 알려요. 지시문은 [claude_review_prompt.md](claude_review_prompt.md)에 있어요.

1. **Claude Code 설치** (서버에서 한 번):
   ```bash
   gcloud compute ssh quant-server --zone asia-northeast3-a --command "curl -fsSL https://claude.ai/install.sh | bash"
   ```
2. **인증 파일 만들기**: 서버의 `~/.config/quant/claude.env`에 둘 중 하나를 넣어요.
   - API 키(사용량만큼 과금): `ANTHROPIC_API_KEY=sk-ant-...`
   - Claude 구독 사용: 서버에서 `claude setup-token`을 실행해 받은 토큰을 `CLAUDE_CODE_OAUTH_TOKEN=...`으로
3. **설정 스크립트 실행**:
   ```bash
   gcloud compute ssh quant-server --zone asia-northeast3-a --command "cd quant_system && bash deploy/setup_claude_review.sh"
   ```
   마지막에 출력되는 공개키를 GitHub 저장소 **Settings → Deploy keys → Add deploy key**에 **Allow write access**를 체크해서 등록하세요.
4. **바로 시험해 보기**: `sudo systemctl start claude-review.service` 후 `ls ~/quant_system/logs/claude_review/`에서 로그를 확인해요.

| 하고 싶은 것 | 명령 (서버) |
|---|---|
| 다음 실행 시각 | `systemctl list-timers claude-review.timer` |
| 자동 분석 끄기 | `sudo systemctl disable --now claude-review.timer` |
| 수치 변경 되돌리기 | `cd quant_system && PYTHONPATH=src:. .venv/bin/python src/strategy_params.py rollback` |

### SOXL 모의 매매 (실주문 없음)

`src/soxl_paper.py`는 키움을 쓰지 않고 yfinance 5분봉만으로 SOXL·SOXS 단타를 모의로 기록해요. 디스코드 알림에는 `🧪 [모의]`가 붙어요. 실계좌 엔진과는 별도 서비스(`quant-soxl-paper`)이고, `update.sh`는 이 서비스가 등록된 경우에만 함께 재시작해요.

| 하고 싶은 것 | 명령 (서버) |
|---|---|
| 처음 등록 | `cd quant_system && bash deploy/setup_soxl_paper.sh` |
| 로그 | `journalctl -u quant-soxl-paper -f` |
| 누적 성적 | `cd quant_system && PYTHONPATH=src:. .venv/bin/python src/soxl_paper.py --report` |
| 끄기 | `sudo systemctl disable --now quant-soxl-paper` |

### SOXL·SOXS 단타 실거래 (실주문, 2026-11-11 켬 → 2026-12-05 꺼 둠)

> 2026-12-05 사용자 결정("단타는 잠깐 멈추고 최대한 손실없는 투자")으로 `SOXL_LIVE=off`예요. 꺼져 있으면 예약 금액도 $0이에요. 모의 기록(`quant-soxl-paper`)은 그대로 돌아요. 다시 켜는 건 사용자가 정해요.

`src/soxl_live.py`. 매매 엔진(`quant-scheduler`) 안에서 돌고, 서버 `config/.env`의 `SOXL_LIVE=on`일 때만 동작해요. 조건(사용자 결정)은 1주, 손절 수익률 -2.5%, 익절 +5%, 마감 10분 전 정리, 종목별 하루 1번이에요. 서킷브레이커는 그대로 적용돼요. 2026-11-16부터는 일반 보유 칸과 별도인 전용 칸을 쓰고, `.env`의 `SOXL_RESERVE_USD`(없으면 $100)를 SOXL·SOXS 몫으로 떼어 둬요. 일반 매매는 나머지 금액으로만 해요.

| 하고 싶은 것 | 명령 (서버) |
|---|---|
| 켜졌는지 확인 | `cd quant_system && grep -c '^SOXL_LIVE=on' config/.env` (1이면 켜짐) |
| 끄기 | `cd quant_system && sed -i 's/^SOXL_LIVE=.*/SOXL_LIVE=off/' config/.env && sudo systemctl restart quant-scheduler` |
| 오늘 로그 | `journalctl -u quant-scheduler --since today -o cat \| grep -E 'SOXL 단타\|분기: soxl'` |

> 끄기는 SOXL·SOXS를 들고 있지 않을 때나 장외 시간에 해요. 들고 있는데 끄면 다음 점검부터 일반 기준(-1.8%)이 적용돼 바로 손절될 수 있어요.

**뉴스 1차 필터** (`src/soxl_news.py`, 2026-11-15 추가): 모의 서비스(`quant-soxl-paper`)가 장중 30분마다 반도체·시장 뉴스를 Gemini로 호재/중립/악재로 판정해 `data/soxl_paper/news_verdicts.jsonl`에 쌓아요. 엔진은 그 파일만 읽고, 악재면 SOXL, 호재면 SOXS 신호에서 진입하지 않아요. 판정이 없거나 45분보다 오래됐으면 진입하지 않아요(2026-11-19부터, 그 전에는 기술 신호대로 샀어요). 키움이 SOXL·SOXS 매수를 거부하면 그날은 더 시도하지 않아요. 스위치는 `.env`의 `SOXL_NEWS_FILTER`예요. 값은 `on`(기본, 줄이 없어도 on), `log`(기록만), `off`가 있고, 바꾸면 `quant-scheduler`를 재시작해요.

| 하고 싶은 것 | 명령 (서버) |
|---|---|
| 오늘 뉴스 판정 | `cd quant_system && tail -5 data/soxl_paper/news_verdicts.jsonl` |
| 차단된 신호 | `journalctl -u quant-scheduler --since today -o cat \| grep 'SOXL 뉴스 필터'` |

### 우량·가치주 보유 (실주문, 2026-11-19 켬)

`src/value_hold.py`. 매매 엔진 안에서 돌고, 서버 `config/.env`의 `VALUE_HOLD=on`일 때만 동작해요(줄이 없으면 꺼짐). 사용자 결정은 "급등주 단타 대신 우량·가치주를 사서 들고 가기, 익절·손절 없이, SOXL은 유지"예요.
- 고르기: 하루 한 번 뒤에서(약 1분) 시총 $100억 이상, PER·ROE·영업이익률·부채비율·현금흐름·베타 기준으로 걸러 `data/value_hold/screen.json`에 저장해요.
- 사기: 뉴욕 10:00~15:00, 하루 1종목, 20일 평균 이하로 눌린 종목만 사요. 일반 보유 칸과 한 종목 예산을 그대로 써요.
- 들고 있기: 익절·손절·장마감 정리가 없어요. -10%·-20%·-30%와 기준 이탈 때 디스코드 알림만 가요. 파는 건 사용자가 키움 앱에서 직접 해요.
- 켜져 있는 동안 급등주 단타·하락장 인버스·QQQ 장세 필터 진입은 쉬어요. SOXL·SOXS 단타와 서킷브레이커(신규 매수 차단)는 그대로예요.

| 하고 싶은 것 | 명령 (서버) |
|---|---|
| 켜졌는지 확인 | `cd quant_system && grep -c '^VALUE_HOLD=on' config/.env` (1이면 켜짐) |
| 오늘 고른 종목 | `cd quant_system && head -c 1500 data/value_hold/screen.json` |
| 오늘 로그 | `journalctl -u quant-scheduler --since today -o cat \| grep -E '우량·가치\|분기: value'` |

> ⚠️ **들고 있는 동안 끄지 마세요.** 끄면 가치 보유 종목에 일반 기준(손절 -1.8%, 익절, 장마감 정리)이 바로 붙어 그날 팔릴 수 있어요. 끄기 전에 사용자와 팔지·계속 들지를 먼저 정해요.

**시장 추세 스위치 (D안)** (`src/value_trend_guard.py`, 2026-12-05 추가): 서버 `config/.env`의 `VALUE_TREND_GUARD=on`이고 `VALUE_HOLD=on`일 때만 동작해요(줄이 없으면 꺼짐). 사용자 결정은 "손절선 대신 시장 전체가 꺾이면 우량·가치를 정리하고 국채에 두기"예요. `max_holdings`는 이때 3으로 써요(`strategy_params`로 바꿈).
- 판정: 뉴욕 날짜마다 한 번, SPY 전날 종가를 200일 평균과 비교해요. 평균의 98% 아래면 꺼짐, 평균 위로 돌아오면 켜짐이에요(그 사이에서는 전날 상태 유지). 결과는 `data/value_hold/trend.json`에 남고, 바뀌면 디스코드로 알려요. 판정을 못 받으면 마지막 판정을 그대로 써요.
- 꺼짐: 주문 시간(개장 15분 뒤~마감 15분 전)에 우량·가치 종목을 모두 현재가 -0.5% 지정가로 팔고, 다 팔리면 남는 현금으로 단기 미국 국채 ETF `SGOV`를 사요.
- 켜짐: 우량·가치를 다시 사요(한 종목은 계좌의 1/4까지). 칸이 비어 있으면 SGOV를 팔아 살 돈을 만들고, 칸이 다 차면 남는 현금을 SGOV에 둬요.
- SGOV는 보유 칸에 세지 않고 손절·장마감 정리·알림이 붙지 않아요. 스위치 매도는 손절이 아니라서 손절 횟수·서킷브레이커에 넣지 않아요. 청산 이유는 `추세 정리(value)`·`국채 정리(value)`이고 자동 조정 근거에서 빠져요.

| 하고 싶은 것 | 명령 (서버) |
|---|---|
| 켜졌는지 확인 | `cd quant_system && grep -c '^VALUE_TREND_GUARD=on' config/.env` (1이면 켜짐) |
| 오늘 판정 | `cd quant_system && cat data/value_hold/trend.json` |
| 오늘 로그 | `journalctl -u quant-scheduler --since today -o cat \| grep -E '추세 스위치\|국채 보관'` |
| 끄기 | `cd quant_system && sed -i 's/^VALUE_TREND_GUARD=.*/VALUE_TREND_GUARD=off/' config/.env && sudo systemctl restart quant-scheduler` (장외 시간에) |

> 스위치를 끄면 SGOV는 일반 가치 보유 종목처럼 다뤄져(자동으로 팔지 않음) 보유 칸 하나를 차지해요. 끄고 나서 SGOV를 어떻게 할지는 사용자와 정해요.

## 8. 노트북(두 번째 PC)에서 작업하기

실제 매매는 서버에서 돌아요. PC에 묶여 있는 건 Claude 작업 환경(코드, gcloud 로그인 등)뿐이라, 노트북에도 같은 환경을 만들면 PC 없이 관리할 수 있어요.

### 방법 1 (추천): 노트북을 작업 PC로 만들기

명령은 노트북의 터미널에서 직접 실행해요. 결과를 Claude에게 붙여 줄 때 토큰이나 키가 보이면 지우고 보내요.

1. **설치** (윈도우). 설치가 끝나면 터미널을 새로 열어요.
   ```bash
   winget install Git.Git Google.CloudSDK
   ```
2. **코드 받기**
   ```bash
   git clone https://github.com/ConverseDDULULU/quant_system.git
   ```
3. **GCP 로그인**: 브라우저가 열리면 서버를 관리하는 구글 계정(`qwer`로 시작하는 Gmail)을 골라요.
   ```bash
   gcloud auth login
   ```
   ```bash
   gcloud config set project project-335ea45f-10a3-467d-8ff
   ```
4. **서버 접속 확인**: `active`가 두 줄 나오면 성공이에요. 처음 접속할 때는 SSH 키를 만들어요. 노트북 사용자 이름이 한글이면 경고가 나와도 계정 이름으로 접속돼요.
   ```bash
   gcloud compute ssh quant-server --zone asia-northeast3-a --command "systemctl is-active quant-scheduler quant-api"
   ```
5. **Claude 앱 연결**: Code 탭에서 받은 `quant_system` 폴더를 열어요. `CLAUDE.md`의 역할·안전 규칙이 그대로 적용돼요.
6. **GitHub push**: 첫 push 때 Git Credential Manager가 GitHub 로그인을 물어요. push는 사용자가 승인한 뒤에만 해요.

PC와 노트북에서 번갈아 작업하면, 시작 전에 항상 최신 코드를 받아요.

```bash
git pull --ff-only origin main
```

**하지 말 것**

- `config/.env`(키움·디스코드·Gemini 키)를 노트북에 복사하지 않아요. 서버 관리에는 필요 없어요.
- `run_all.bat`의 매매 엔진을 켜지 않아요. 서버와 같은 계좌로 주문이 두 번 나가요.
- 노트북에서 `KiwoomClient`로 로그인하는 스크립트를 돌리지 않아요. 같은 앱키로 로그인하면 서버 엔진의 토큰이 끊길 수 있어요.

**옮겨 가지 않는 것**: 대화 기록, 예약 작업, Claude 메모리는 PC에 남아요. 중요한 운영 규칙은 `CLAUDE.md`와 이 문서에 있어요.

### 방법 2: Remote Control로 PC 세션 이어 쓰기

Claude 앱의 Remote Control로 PC에서 돌고 있는 세션을 노트북에서 이어 써요. 노트북에 따로 설치할 게 없고 대화 기록도 그대로지만, 명령은 PC에서 실행되므로 **PC가 켜져 있어야 해요.**

## ⚠️ 주의

- **로컬 PC와 서버에서 동시에 엔진을 켜지 마세요.** 같은 계좌로 주문이 두 번 나갑니다. 서버 가동 후에는 `run_all.bat`의 매매 엔진(3번)을 실행하지 마세요.
- 이 GitHub 저장소는 **공개(public)** 상태입니다. 비밀키는 올라가지 않지만 매매 전략 코드는 누구나 볼 수 있습니다.
