# loop-ad Decision API

[![CI](https://github.com/5giran/loop-ad_decision/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/5giran/loop-ad_decision/actions/workflows/ci.yml)
[![Run Contract Gate](https://github.com/5giran/loop-ad_decision/actions/workflows/run-contract-gate.yml/badge.svg?branch=main)](https://github.com/5giran/loop-ad_decision/actions/workflows/run-contract-gate.yml)

숙박 프로모션의 고객군 분석, 콘텐츠 생성, 실험 배정, 성과 평가를 처리하는 FastAPI 서비스입니다. 크래프톤 정글 팀 프로젝트 [krafton-jungle-project-4team/loop-ad_decision](https://github.com/krafton-jungle-project-4team/loop-ad_decision)의 fork이고, 원본은 git 기준 기여자 5명이 2026-06-25부터 10-05까지 만들었습니다. 서비스 자체의 설명은 [docs/service-overview.md](docs/service-overview.md)에 있습니다.

이 README는 그중 **제가 한 일**을 다룹니다. 두 시기로 나뉩니다.

- **팀 프로젝트 기간.** 실행 생성·고객 배정·성과 평가·next-loop API가 있는 `app/decision`에 추가된 코드의 75%가 제 커밋입니다. 원본 저장소에 병합된 제 PR은 52개입니다.
- **fork 이후.** 제가 만든 API가 부하를 받을 때 어떻게 동작하는지 로컬에서 재현했고, 측정으로 확인된 문제만 고쳤습니다. 모든 변경은 이 저장소의 [병합된 PR](https://github.com/5giran/loop-ad_decision/pulls?q=is%3Apr+is%3Amerged)로 남아 있습니다.

## 한눈에 보기

| 문제 | 한 일 | 측정 결과 | 근거 |
| --- | --- | --- | --- |
| commit이 실패했는데 클라이언트는 HTTP 200을 받는다 | 실제 PostgreSQL에서 API를 검증하는 도구(Run Contract Gate)를 만들어 결함을 재현하고 수정 | 수정 전: 200 응답 뒤 commit 실패. 수정 후: 500과 전체 rollback. 시나리오 27개와 제어 검사 54개가 PR마다 실행됨 | [사례 1](#사례-1-성공-응답을-보낸-뒤에-commit이-실패한다) |
| 배치 하나가 도는 동안 서버 전체가 응답하지 않는다 | 서비스 호출을 이벤트 루프 밖으로 옮김 | 배치 중 `/health` 최대 지연 105.1초 → 66.4ms | [사례 2](#사례-2-배치-하나가-서버-전체를-멈춘다) |
| 동시 요청이 PostgreSQL 연결 한도를 넘으면 요청이 실패한다 | 요청이 첫 쿼리를 보낼 때 크기 5의 풀에서 연결을 빌리게 함 | 가상 사용자 200명에서 run 생성 오류율 27.13% → 0%, 처리량 54.0 → 161.3 req/s | [사례 2](#사례-2-배치-하나가-서버-전체를-멈춘다) |
| 사용자 100만 명의 배정 배치가 3.86시간 걸린다 | 단계별로 재서 시간의 99%를 쓰는 검증 조회 문장 하나를 찾고, 그 문장의 결과를 고정하는 검증 시나리오를 먼저 추가한 뒤 다시 씀 | 배치 13,910초 → 132초, 고친 문장 9,167초 → 3.2초. DB에 남은 결과는 같음 | [사례 3](#사례-3-100만-명-배치-시간의-99는-검증-조회-하나였다) |
| 사용자 100만 명에서 벡터 검색이 느리다 | HNSW 인덱스 설정을 사전 기준으로 탐색 | 후보 검색 p95: Exact 113.20ms, HNSW 6.94ms(Recall@500 0.988). 고객군 전체 멤버 판정은 기준 미달. 서비스 설정은 바꾸지 않음 | [사례 4](#사례-4-ann-검색-통과한-것과-통과하지-못한-것) |

수치는 모두 한 대의 로컬 머신에서 같은 조건으로 잰 비교입니다. 위 네 줄은 수정 전후이고, 마지막 줄은 두 검색 방식의 비교입니다. 운영 환경의 수치가 아닙니다.

## 사례 1. 성공 응답을 보낸 뒤에 commit이 실패한다

### 문제: commit된 뒤의 상태를 확인하는 테스트가 없었다

광고 실험을 시작하는 run 생성 API는 같은 요청이 다시 와도 run을 하나만 만들어야 하고, 중간에 실패하면 행이 반쯤 남으면 안 됩니다. 기존 테스트는 이 동작을 fake repository와 commit 호출을 기록하는 가짜 연결로 검사했습니다. 실제 요청이 실제 PostgreSQL에 commit된 뒤의 상태를 확인하는 테스트는 없었습니다.

### 한 일: 실제 PostgreSQL로 판정하는 Gate를 만들었다

실제 FastAPI 앱에 요청을 보내고, commit이 끝난 뒤 별도 연결로 DB를 다시 읽어 판정하는 검증 도구(Run Contract Gate)를 만들었습니다. 스키마는 팀의 계약 저장소에서 커밋 SHA를 고정해 받아 옵니다.

### 찾은 것: DB는 거절했는데 클라이언트는 200을 받았다

처음 실행한 시나리오 두 개 중 하나(RCG-07)에서 결함이 재현됐습니다. run과 고객군의 연결을 일부러 빠뜨리면 PostgreSQL의 지연 제약이 commit을 거절해야 합니다. DB는 실제로 거절했고 행도 남지 않았습니다. 그런데 클라이언트는 HTTP 200을 받았습니다. ASGI 수준에서 기록한 순서는 `응답 시작(200)` → `응답 본문 완료` → `CheckViolation`이었습니다.

원인은 FastAPI가 `yield`를 쓰는 의존성의 정리 단계를 응답을 보낸 뒤에 실행한다는 점입니다. commit이 그 정리 단계에 있었습니다. 팀 프로젝트 때 제가 쓴 코드입니다.

### 고르지 않은 방법

검토한 대안과 고르지 않은 이유는 Gate를 만들 때 개발 계획 문서에 적어 두었습니다([개발 계획 5절](docs/run-contract-gate/implementation-plan.md#5-대안과-선택-이유)).

- **fake 테스트를 더 쓰기:** 실제 SQL, 제약, 트랜잭션 경계를 확인하지 못합니다.
- **계약 저장소의 SQL 검사만 다시 돌리기:** 애플리케이션의 재시도와 응답까지는 보지 못합니다.
- **외부 서비스와 Dashboard까지 한 번에 묶는 E2E:** 첫 단계의 비용이 커서 뒤로 미뤘습니다.
- **최신 스키마를 필수 기준으로 삼기:** 무관한 외부 변경이 판정을 흔듭니다. 그래서 고정 스키마는 필수로, 최신 스키마는 경고로 나눴습니다.

### 고친 것: 응답을 보내기 전에 commit하게 했다

run 생성 엔드포인트의 의존성을 `scope="function"`으로 바꿔 응답 전에 commit하게 했습니다([upstream PR #394](https://github.com/krafton-jungle-project-4team/loop-ad_decision/pull/394)). 수정 뒤 같은 시나리오는 HTTP 500과 전체 rollback으로 끝납니다. Gate 구현과 섞이지 않도록 서비스 수정을 별도 PR로 먼저 병합했습니다.

### 지금: PR마다 시나리오 27개와 제어 검사 54개를 실행한다

Gate는 고정 스키마와 최신 스키마 각각에서 시나리오 27개를, 판정기 자체를 검사하는 제어 검사 54개와 함께 실행합니다. 서로 다른 DB 세션이 실제로 잠금을 기다리는 동시성 시나리오 4개가 포함됩니다. 이 fork에서는 `main` 대상 PR마다 실행됩니다.

```bash
./scripts/run-contract-gate.sh   # Docker 필요. 약 40초
```

### fork에서 이어서 한 일: 같은 구조가 남은 엔드포인트 3개를 고쳤다

PR #394는 run 생성 엔드포인트 하나만 고쳤습니다. 사례 3의 배치 프로파일링을 준비하면서 배정 빌드, run 평가, 실험 평가 엔드포인트 3개에 같은 구조가 남아 있는 것을 찾았습니다. commit이 실패하는 연결을 물려 보니 세 곳 모두 HTTP 200을 응답했습니다. 같은 방식으로 고쳤고, 트랜잭션을 받는 엔드포인트가 이 설정을 빠뜨리면 실패하는 테스트를 추가했습니다([PR #8](https://github.com/5giran/loop-ad_decision/pull/8)).

### 한계

- Gate가 보장하는 것은 고정한 스키마와 고정한 실행 환경에서의 동작입니다. 운영 환경의 FastAPI 버전이나 실제 장애 여부는 확인하지 않았습니다.
- Dashboard가 Gate의 출력을 소비하는 쪽 검증은 원본 저장소의 특정 revision 조합에서만 통과를 확인했고, 이 fork에서는 다시 실행하지 않았습니다.

자세한 기록은 [docs/run-contract-gate/](docs/run-contract-gate/README.md)에 있습니다.

## 사례 2. 배치 하나가 서버 전체를 멈춘다

### 문제: 동기 서비스 코드가 이벤트 루프를 막는다

`app/decision/router.py`의 엔드포인트 5개는 `async def`인데, 그 안에서 DB를 기다리는 동기 서비스 코드를 직접 불렀습니다. 팀 프로젝트 때 제가 쓴 코드입니다. 서버는 uvicorn 프로세스 하나라서, 이 구조에서는 요청 하나가 DB를 기다리는 동안 이벤트 루프가 멈추고 다른 요청은 전부 기다립니다. 코드를 읽으면 그렇게 보였지만, 실제로 얼마나 멈추는지는 잰 적이 없었습니다.

### 잰 것: 배치가 도는 동안 `/health` 지연이 최대 105.1초였다

사용자 10만 명인 프로모션의 배정 배치(약 108초)를 돌리면서 `/health`를 초당 10번 불렀습니다. 기준은 측정 전에 정했습니다. 팀 인프라는 ALB 헬스체크를 기본 설정으로 `/health`에 걸어 두었으므로, 그 타임아웃인 5초를 넘기면 실패로 봤습니다.

| 배치 중 `/health` (5회 중앙값) | 수정 전 | 수정 후 |
| --- | ---: | ---: |
| 최대 지연 | 105.1초 | 66.4ms |
| p99 | 104.1초 | 14.3ms |
| 5초를 넘긴 응답 | 실행마다 1,026~1,119건 | 0건 |

수정 전에는 `/health`가 5초를 넘긴 구간이 102~112초 이어졌습니다. ALB 기본 설정(30초 간격, 2회 연속 실패)을 적용하면 하나뿐인 태스크가 unhealthy로 판정되는 길이입니다. 실제 ALB 뒤에서 관찰한 것은 아니고, 측정한 지연에 문서의 기본값을 적용한 계산입니다.

### 고친 것: 서비스 호출을 이벤트 루프 밖으로 옮겼다

서비스 호출을 `run_in_threadpool`로 넘겼습니다([PR #5](https://github.com/5giran/loop-ad_decision/pull/5)). 배치 자체는 빨라지지 않았습니다(108.7초 → 107.9초). 바뀐 것은 배치가 도는 동안 다른 요청이 처리된다는 점입니다.

### 이 수정이 만든 다음 질문: 동시에 실행돼도 run은 하나만 생기는가

수정 전에는 이벤트 루프가 서비스 코드를 한 번에 하나씩 실행했으니, 한 프로세스 안에서는 요청끼리 DB에서 경합할 일이 없었습니다. 수정 후에는 실제로 동시에 실행됩니다. 그래서 같은 run 생성 요청을 10·50·200개씩 한꺼번에 보내 run이 하나만 만들어지는지 확인했습니다([PR #6](https://github.com/5giran/loop-ad_decision/pull/6)).

- **수정 후 코드는 20회 모두 run 하나만 남겼습니다.** 요청 10개가 동시에 insert를 시도하면 9개가 지고, 진 요청은 먼저 만들어진 run을 돌려받습니다. 이 경로가 실제로 실행된 횟수를 API 로그에서 셌습니다.
- **예상하지 못한 것: 수정 전 코드는 같은 요청 50개에 5회 모두 멈췄습니다.** 응답이 하나도 나가지 않았고, 프로세스를 다시 띄우기 전에는 풀리지 않았습니다.

  멈춘 프로세스의 스레드 스택과 PostgreSQL 세션을 채취해 보니 이랬습니다. 요청 A가 insert를 마치고 commit을 작업 스레드에 넘기려는 사이에 이벤트 루프가 요청 B를 실행했고, B는 A의 커밋되지 않은 행을 기다리며 이벤트 루프를 붙잡았습니다. A는 이벤트 루프가 풀려야 commit할 수 있습니다.

  PostgreSQL에는 한 세션이 다른 세션을 기다리는 것으로만 보여서 교착으로 감지되지 않습니다. 위의 `run_in_threadpool` 수정(PR #5)이 이 정지도 함께 없앴습니다.
- **남은 문제.** 요청 200개에서는 run은 하나였지만 매번 101개가 HTTP 500을 받았습니다. 500의 원인은 전부 PostgreSQL 연결 한도(`too many clients already`)였습니다.

### 연결 한도: 연결 수가 스레드 수가 아니라 요청 수를 따라갔다

이전 코드는 요청마다 PostgreSQL 연결을 새로 열었고, 여는 곳이 FastAPI 의존성이었습니다. 의존성은 연결을 연 뒤 워커 스레드를 돌려주고, 서비스 호출을 실행할 스레드를 다시 기다립니다. 스레드를 기다리는 요청도 이미 연결을 하나씩 쥐고 있어서, 연결 수가 스레드 수(40)가 아니라 들어와 있는 요청 수를 따라갔습니다.

가상 사용자 10·50·100·200명이 run 생성 또는 평가 요청을 30초 동안 반복해 보내는 조건 8개를, 코드 변형 6개로 5회씩 쟀습니다([PR #7](https://github.com/5giran/loop-ad_decision/pull/7)). 아래는 가상 사용자 200명의 중앙값입니다.

| 변형 | run 생성: 처리량 / 오류율 | 평가: 처리량 / 오류율 |
| --- | ---: | ---: |
| 이전 코드 | 54.0 req/s / 27.13% | 33.2 req/s / 44.33% |
| 연결을 첫 쿼리에서 열기만 함 (풀 없음) | 51.1 req/s / 0% | 33.9 req/s / 0.79% |
| 풀(10개)만 넣고 의존성에서 빌림 | 0.3 req/s / 82.76% | 0.3 req/s / 81.72% |
| 풀(5개)에서, 첫 쿼리를 보낼 때 빌림 | 161.3 req/s / 0% | 53.5 req/s / 0% |

- **풀만 넣으면 오히려 멈춥니다.** 세 번째 변형은 이 가설을 확인하려고 만든 것이고 병합하지 않았습니다. 풀이 비면 연결을 기다리는 요청이 워커 스레드를 붙잡고, 연결을 쥔 요청은 스레드를 얻지 못해 연결을 돌려주지 못합니다. 가상 사용자 100명부터 요청의 75~83%가 실패했습니다.
- **연결을 늦게 여는 것만으로는 한도가 뒤로 밀릴 뿐입니다.** 두 번째 변형은 평가 200명에서 여전히 연결 한도에 닿았습니다.
- **풀 크기는 5·10·20을 재서 5로 정했습니다.** 조건 8개 모두에서 5가 가장 빨랐습니다(차이 3~13%). 원인은 재지 않았습니다. API 컨테이너가 1 vCPU이고 프로세스가 하나라는 조건에서 나온 값입니다.

앞의 동시 요청 확인(PR #6)에서 남았던 동시 200개 요청도 다시 보냈습니다. 이전 코드는 5회 모두 101개가 500을 받았고, 풀을 넣은 코드는 5회 모두 200개가 전부 200을 받았습니다.

### 풀을 넣으면서 제가 만든 문제: 세션이 전부 끊기면 첫 요청이 503을 받았다

**증상.** 사례 3에서 실행 계획을 채취하려고 풀의 DB 세션을 전부 끊었다가 발견했습니다. PostgreSQL이 풀의 세션 5개를 한꺼번에 끊으면(재시작이나 failover에서 생기는 상황) 그다음 첫 요청이 10초를 기다린 뒤 503을 받았습니다. DB는 이미 연결을 받고 있었습니다.

**원인.** psycopg_pool은 연결을 하나 꺼내 확인하고, 죽어 있으면 0·1·2·4초 간격으로 다음 연결을 꺼냅니다. 죽은 세션 5개를 차례로 만나는 동안 풀 대기 한도 10초가 지나갔습니다.

**수정.** 확인이 한 번 실패하면 풀에 남은 연결을 그 자리에서 모두 점검하도록 고쳤습니다([PR #10](https://github.com/5giran/loop-ad_decision/pull/10)).

**확인.** 로컬 스택에서 요청이 없을 때 세션 5개를 끊고 run 생성 요청을 보내는 확인을 수정 전후로 5회씩 했습니다. 수정 전에는 5회 모두 첫 요청이 10.015초(중앙값) 뒤 503을 받았고, 수정 후에는 5회 모두 0.026초(중앙값)에 200을 받았습니다. PostgreSQL이 한동안 연결을 받지 못하는 실제 재시작 구간이나, 요청 처리 도중에 끊기는 경우는 확인하지 않았습니다.

### 한계

- 부하 도구, API, DB가 한 대의 머신에서 함께 돕니다.
- 가상 사용자 200명은 실제 트래픽의 추정이 아니라 연결 한도를 넘기려고 고른 값입니다.
- 풀 크기 5는 API 프로세스 하나에서 고른 값이라, 태스크를 여러 개 띄우면 연결 수는 태스크 수 × 5가 됩니다.
- 풀은 `app/decision`의 엔드포인트 5개만 씁니다.

## 사례 3. 100만 명 배치 시간의 99%는 검증 조회 하나였다

### 배경: 두 번 고쳤지만 실제 DB에서 잰 수치가 없었다

배정 배치는 프로모션 대상 사용자를 고객군별 실험군에 나눠 저장합니다. 팀 프로젝트 때 저는 이 배치가 큰 규모에서도 돌도록 두 번 고쳤습니다. 사용자별 조회를 묶음 조회로, 행별 insert를 `unnest` 한 문장으로 바꿨고([upstream PR #135](https://github.com/krafton-jungle-project-4team/loop-ad_decision/pull/135)), 1만 명 상한을 keyset pagination으로 없앴습니다([upstream PR #206](https://github.com/krafton-jungle-project-4team/loop-ad_decision/pull/206)).

두 PR에는 실제 DB에서 얼마나 걸리는지 잰 수치가 없습니다. #135의 본문에는 실제 DB에서의 소요 시간과 쿼리 수는 따로 확인해야 한다고 적었습니다.

그 뒤 배정은 run에 묶인 고객군 스냅샷을 읽는 경로로 바뀌었고([upstream PR #288](https://github.com/krafton-jungle-project-4team/loop-ad_decision/pull/288), 제 PR), fork에서 잰 것은 이 경로입니다.

### 잰 것: 배치를 단계별로 나눠 쟀다

질문 세 개를 측정 전에 정했습니다.

1. 배치 시간의 절반 이상을 쓰는 단계가 있는가
2. 메모리는 사용자 수에 비례해 늘어나는가
3. 트랜잭션 하나가 얼마나 오래 열려 있는가

API 코드는 그대로 두고 서버를 시작할 때 타이머를 덧씌워서, 사용자 10만·50만·100만 명의 배치를 5회씩 단계별로 쟀습니다. 타이머가 배치를 느리게 하는 정도는 10만 명에서 타이머 없는 실행과 비교했고 차이는 0.3% 이하였습니다.

### 예상과 달랐던 것: 조회 문장 하나가 시간의 99.1%를 썼다

계획을 세울 때 코드를 읽고 꼽은 후보는 ClickHouse 읽기, 재정렬, insert였습니다. 실제로는 100만 명 배치 3.86시간의 99.1%를 run에 묶인 스냅샷을 검증하는 조회 문장 하나가 썼습니다. 제가 #288에서 쓴 문장이고, 배치 한 번에 세 번 실행됩니다.

"예약이 없는 멤버가 한 명도 없다"를 `NOT EXISTS` 안의 `NOT EXISTS`로 썼는데, PostgreSQL은 이것을 Nested Loop Anti Join으로 실행했습니다. 플래너는 안쪽의 예약 행을 1행으로 추정했고 실제로는 멤버 수만큼 있었습니다. 그래서 비교 횟수가 멤버 수의 제곱으로 늘었습니다. 10만 명에서 문장을 한 번 실행할 때 약 11억 쌍을 비교했고, 배치 시간도 사용자 수의 제곱에 가깝게 늘었습니다(크기 사이의 지수 2.23, 2.07).

### 고친 것: 고르는 규칙을 먼저 정하고 문장을 다시 썼다

문장을 다시 쓰는 방법 두 가지를 후보로 두고, 고르는 규칙을 측정 전에 적었습니다.

1. 결과가 같아야 합니다. 이 문장이 거부해야 하는 여섯 가지 상태(멤버의 예약이 없음, 해제됨, 다른 분석·고객군·배분 계획·스냅샷의 예약)를 Run Contract Gate에 먼저 추가해 기존 문장에서 통과시켰습니다. 문장의 조건을 하나씩 지운 변이 여섯 개를 돌려, 변이마다 해당 시나리오만 실패하는 것도 확인했습니다.
2. 후보마다 통계가 있는 상태와 없는 상태, 10만 명과 50만 명에서 실행 계획을 받습니다. 한 번이라도 수정 전 시간의 절반을 넘기면 버립니다.

후보 두 가지의 결과는 이랬습니다.

- **바깥 `NOT EXISTS`를 `count(*) = 0`으로 바꾼 후보(버림):** 통계가 있으면 더 빨랐지만, 통계가 없는 50만 명 실행에서 원래 계획으로 돌아가 1,334.9초가 걸렸습니다(수정 전 중앙값 1,083.0초).
- **멤버 집합에서 예약 집합을 `EXCEPT`로 빼는 후보(선택):** 네 조건 모두 2초 안에 끝났습니다. 이 형태에는 플래너가 방법을 골라야 하는 조인이 없습니다([PR #11](https://github.com/5giran/loop-ad_decision/pull/11)).

| 사용자 | 배치 시간: 수정 전 → 후 (5회 중앙값) | 고친 문장 (배정 요청, 2회 실행) |
| ---: | ---: | ---: |
| 10만 | 90.89초 → 12.34초 | 53.47초 → 0.848초 |
| 50만 | 3,311.4초 → 61.79초 | 2,168.2초 → 1.70초 |
| 100만 | 13,910.2초(3.86시간) → 132.2초 | 9,167.4초 → 3.21초 |

배치가 DB에 남긴 결과는 수정 전후가 같았습니다(행 수와, 누가 어느 고객군·실험군에 배정됐는지의 md5 지문). 수정을 `main`의 다른 변경과 합친 트리로도 크기마다 5회 더 실행했고, 100만 명 배치는 131.1초(중앙값)였으며 지문도 같았습니다.

### 고치지 않은 것: 메모리 사용량과 트랜잭션 길이

나머지 두 질문의 답은 그대로입니다.

- **메모리는 사용자 수에 비례해 늘어납니다.** 배정 대상 한 명에 약 1.66KB이고, 100만 명에서 RSS 최대값이 1,144MiB로 컨테이너 한도(2,048MiB)의 55.9%였습니다. 멤버를 페이지로 읽지만 전부 모은 뒤에 처리하기 때문입니다.
- **요청 하나가 트랜잭션 하나입니다.** 수정 후에도 100만 명의 배정 트랜잭션은 107.2초 동안 열려 있습니다. 페이지마다 commit하면 줄일 수 있지만, 배치가 중간에 실패했을 때 Dashboard가 읽는 데이터의 상태가 달라지므로 이번에는 바꾸지 않았습니다.

### 측정 중에 생긴 일: 노트북이 잠들어 무효 규칙을 추가했다

100만 명 실행 도중 노트북이 잠든 적이 있습니다. 메모리 표본이 11번, 합쳐서 5,952초 끊겨 있었습니다.

사전에 정한 무효 규칙에는 이런 경우가 없었습니다. 표본이 30초 넘게 끊긴 실행은 무효로 한다는 규칙을 추가했고, 값을 본 뒤에 정한 규칙이라는 점과 버린 값(14,301초), 규칙을 적용하지 않았을 때의 중앙값(13,991.9초)을 보고서에 적었습니다. 같은 규칙에 한 번 더 걸린 실행까지 두 번을 다시 쟀습니다.

### 한계

- 합성 데이터이고, 모든 실행은 seed 직후 `ANALYZE`를 한 상태에서 시작합니다. 운영 DB에서 run 생성 시점의 통계가 어떤 상태인지는 재지 않았습니다.
- 통계가 없는 상태는 후보마다 크기별로 한 번씩만 봤고, 그 상태에서 어느 계획이 나오는지는 실행마다 달랐습니다.

보고서는 [performance-tests/decision-api/…/assignment-batch-profile-v1/report.md](performance-tests/decision-api/evidence/experiments/assignment-batch-profile-v1/report.md)에 있습니다.

## 사례 4. ANN 검색: 통과한 것과 통과하지 못한 것

### 배경: Exact로 시작했다가 규모 가정을 버리고 ANN을 넣었다

ANN은 팀 프로젝트 때 제가 쓰자고 주장해서 넣은 기술입니다. 처음에는 Exact로 구현했습니다. 매칭 한 번이 훑는 고객군이 run마다 몇 백 개 이하일 것이라 보았고, 그 규모에서 ANN은 과한 설계라고 판단했습니다. 프로젝트가 대용량 처리를 목표로 하면 훑는 고객군이 수천 개 이상으로 커진다고 보고 이 가정을 버렸습니다.

그래서 배정에 HNSW로 후보를 줄인 뒤 Exact로 다시 순위를 매기는 구조를 넣었습니다([upstream issue #119](https://github.com/krafton-jungle-project-4team/loop-ad_decision/issues/119), [upstream PR #123](https://github.com/krafton-jungle-project-4team/loop-ad_decision/pull/123)). 그 뒤 배정에는 고객군 검색이 확정한 스냅샷을 읽는 경로가 생겼고(사례 3), 그 고객군 검색에 사용자 수에 따라 Exact와 ANN을 나누는 경로를 넣었습니다([upstream PR #288](https://github.com/krafton-jungle-project-4team/loop-ad_decision/pull/288)).

아래 실험은 이 고객군 검색을 잰 것입니다.

### 문제: 전수 비교는 느리고 HNSW는 일부 사용자를 놓친다

고객군과 가까운 사용자를 찾는 검색은 64차원 행동 벡터의 코사인 거리로 순위를 매깁니다. 전수 비교(Exact)는 사용자 100만 명에서 p95가 113ms였습니다. pgvector의 HNSW 인덱스는 더 빠르지만 근사 검색이라 일부 사용자를 놓칩니다.

### 기준: 측정 전에 정했다

- Recall@K와 그 Wilson 하한이 둘 다 0.95 이상
- ANN p95가 Exact p95의 80% 이하
- 실제로 HNSW 인덱스를 쓴 실행 계획
- 디스크 spill과 OOM 없음

캐시가 데워진 상태(300회)와 PostgreSQL을 재시작한 직후(30회, OS의 디스크 캐시는 비우지 않음)를 따로 쟀습니다.

### 통과한 것: 사용자 100만 명의 후보 검색

상위 K명의 후보를 찾는 검색은 100만 명에서 후보 유형·K·HNSW 설정의 조합 네 개가 기준을 통과했습니다. 아래는 그중 대표 조합(`funnel_recovery`, K=500, `ef_search=200`)을 75만 명과 100만 명에서 확인한 결과입니다.

| 사용자 수 | 캐시 상태 | Exact p95 | HNSW p95 | 배율 | 판정 |
| ---: | --- | ---: | ---: | ---: | --- |
| 75만 | 데워짐 | 81.15ms | 7.73ms | 10.50배 | 참고(재시작 직후가 실패) |
| 75만 | 재시작 직후 | 80.38ms | 95.03ms | 0.85배 | 실패 |
| 100만 | 데워짐 | 113.20ms | 6.94ms | 16.31배 | 통과 |
| 100만 | 재시작 직후 | 131.03ms | 28.13ms | 4.66배 | 통과 |

두 크기 모두 Recall@500은 0.988, Wilson 하한은 0.9741이었습니다.

### 통과하지 못한 것: 75만 명의 재시작 직후와 전체 멤버 판정

**75만 명의 재시작 직후.** 75만 명에서는 재시작 직후에 HNSW가 Exact보다 느렸습니다. 그래서 "75만 명부터 빠르다"가 아니라 "100만 명에서 처음으로 두 조건을 모두 통과했다"로 기록했습니다.

**전체 멤버 판정.** 후보 검색이 아니라 고객군의 전체 멤버를 ANN으로 정하는 단계는 설정 46개를 시험했지만 사전 확인을 통과한 것이 없었습니다.

### 서비스에 바뀐 것은 없다

이 실험으로 서비스의 검색 정책을 바꾸지 않았습니다. 통과한 조합 네 개도 후보 유형과 K에 따라 설정이 달라서, 공통으로 쓸 설정을 정하지 못했습니다.

서비스는 실험 전부터 있던 경로를 그대로 씁니다(`app/analysis/audience_search.py`). 경로는 검색 대상 사용자 수로 나뉩니다.

- **5만 명 이하:** Exact로 찾습니다.
- **50만 명까지:** Exact 결과를 쓰면서 ANN 결과와 비교만 합니다.
- **50만 명 초과:** ANN으로 찾은 뒤 찾지 못한 사용자에서 표본을 뽑아 recall을 추정하고, 그 하한이 0.95에 못 미치면 Exact로 대체합니다.

### 측정 데이터와 보고서

측정 도중 메모리(RSS) 측정에 결함이 있던 1차 데이터는 무효로 하고 결론에서 뺐습니다. 최종 데이터는 약 11시간 동안 잰 5,687개 셀입니다. 보고서는 [performance-tests/ann-search/](performance-tests/ann-search/evidence/experiments/ann-efficiency-recovery-v1/report.md)에 있습니다([upstream PR #401](https://github.com/krafton-jungle-project-4team/loop-ad_decision/pull/401)).

## 구조

```mermaid
flowchart LR
    Dashboard["Dashboard<br/>(운영자 화면, 광고 서빙)"]
    subgraph API["Decision API (FastAPI, 이 저장소)"]
        direction TB
        Analysis["고객군 분석<br/>app/analysis"]
        Generation["콘텐츠 생성<br/>app/generation"]
        Run["실행 생성<br/>app/decision"]
        Assignment["고객 배정<br/>app/decision"]
        Evaluation["성과 평가<br/>app/decision"]
        NextLoop["next-loop<br/>app/decision"]
    end
    PG[("PostgreSQL + pgvector<br/>배정·실험·콘텐츠")]
    CH[("ClickHouse<br/>행동·노출·예약 이벤트")]

    Dashboard -->|라이프사이클 요청| API
    Analysis --> Generation --> Run --> Assignment --> Evaluation --> NextLoop
    API --> PG
    CH --> API
    PG -->|조회만| Dashboard

    classDef mine fill:#dbeafe,stroke:#1d4ed8,color:#111827;
    class Run,Assignment,Evaluation,NextLoop mine;
```

파란색이 제 커밋이 대부분인 영역입니다. Decision API는 계산 결과를 DB에 쓰는 서비스이고, 광고가 노출되는 시점에는 호출되지 않습니다. Dashboard가 저장된 결과를 DB에서 읽습니다.

## 직접 실행해 보기

Docker만 있으면 됩니다. API 키는 필요 없습니다.

```bash
make demo-up            # PostgreSQL, ClickHouse, API를 띄운다
make demo-seed          # 합성 프로모션과 사용자 2,000명을 넣는다
make demo-walkthrough   # run 생성(2회, 멱등 확인) → 고객 배정 → 성과 평가
make demo-down
```

콘텐츠 생성과 next-loop는 OpenAI·Gemini·S3가 필요해서 데모에 넣지 않았습니다. 데모가 확인하는 것과 합성 데이터의 범위는 [docs/local-demo.md](docs/local-demo.md)에 있습니다.

```bash
pytest -q                          # 단위·API 테스트 2,003개
./scripts/run-contract-gate.sh     # 실제 PostgreSQL 검증 (Docker)
python performance-tests/decision-api/tools/validate_evidence.py   # 커밋된 실험 증거를 다시 계산해 대조
```

## 팀의 일과 제 일

원본 저장소의 fork 시점(`39b7237`)까지, 병합 커밋을 뺀 추가 줄 수를 git으로 센 값입니다.

| 경로 | 내용 | 제 커밋의 비율 |
| --- | --- | ---: |
| `app/decision` | 실행 생성, 고객 배정, 성과 평가, next-loop | 75% |
| `app/internal` | 내부 배치 API | 61% |
| `offline_evaluation` | 봉인 평가와 외부 데이터셋 검증 | 52% |
| `app/analysis` | 고객군 추천, 행동 벡터 | 27% |
| `app/generation` | 콘텐츠·이미지 생성 | 11% |
| `app/uplift` | uplift 학습·검증 | 0% |
| `tests/run_contract_gate`, `tools/run_contract_gate` | Run Contract Gate | 100% |
| `performance-tests/ann-search` | ANN 검색 실험 | 100% |

줄 수는 누가 어느 영역을 주로 썼는지만 보여 줍니다. 설계 결정을 누가 했는지는 보여 주지 않습니다. 계약 스키마(DDL), Dashboard, 인프라는 다른 저장소에 있고 제 작업이 아닙니다.

`app/decision`은 팀원과 함께 작업한 모듈입니다. 그 안에서 제가 쓴 부분은 전적으로 제 책임입니다. 사례 1~3의 중심에 있는 결함 세 가지는 git blame으로 확인하면 제가 쓴 코드에 있었습니다. 응답 뒤에 commit하던 트랜잭션 의존성(사례 1), 동기 서비스를 직접 부르던 `async def` 엔드포인트(사례 2), 배치 시간의 99%를 쓰던 검증 조회 문장(사례 3)입니다.

fork 이후의 변경은 전부 이 저장소의 PR입니다.

| PR | 종류 | 내용 |
| --- | --- | --- |
| [#1](https://github.com/5giran/loop-ad_decision/pull/1) | fork 설정 | fork에서는 팀 AWS 배포 워크플로를 건너뛰게 하고, `*.md` 전체를 무시하던 `.gitignore`를 정리 |
| [#2](https://github.com/5giran/loop-ad_decision/pull/2) | CI | PR과 `main`에서 pytest(Python 3.11·3.12)와 ruff 실행 |
| [#3](https://github.com/5giran/loop-ad_decision/pull/3) | Gate 재검증 | 병합 이후의 `main`에서 Run Contract Gate를 다시 실행해 기록 |
| [#4](https://github.com/5giran/loop-ad_decision/pull/4) | 로컬 데모 | API 키 없이 run 생성 → 배정 → 평가를 실행하는 Docker 스택과 CI smoke |
| [#5](https://github.com/5giran/loop-ad_decision/pull/5) | 실험 1 | 서비스 호출을 이벤트 루프 밖으로 옮김. 부하 실험 하네스 추가 |
| [#6](https://github.com/5giran/loop-ad_decision/pull/6) | 실험 2 | 같은 run 생성 요청이 동시에 올 때 run 하나로 수렴하는지 검증 |
| [#7](https://github.com/5giran/loop-ad_decision/pull/7) | 실험 3 | 커넥션 풀 도입, 연결을 첫 쿼리에서 빌리게 변경, 트랜잭션 처리 코드를 한 곳으로 정리 |
| [#8](https://github.com/5giran/loop-ad_decision/pull/8) | 수정 | 쓰기 엔드포인트 3개도 성공 응답 전에 commit하게 변경 |
| [#9](https://github.com/5giran/loop-ad_decision/pull/9) | 리팩터링 | 3,000줄이 넘던 `app/decision/repositories.py`를 패키지로 분리(로직 변경 없음) |
| [#10](https://github.com/5giran/loop-ad_decision/pull/10) | 수정 | DB 세션이 전부 끊긴 뒤 첫 요청이 10초 뒤 503을 받던 풀 복구 문제 수정 |
| [#11](https://github.com/5giran/loop-ad_decision/pull/11) | 실험 4 | 배정 배치를 단계별로 프로파일링하고, 시간의 99%를 쓰던 검증 조회 문장을 `EXCEPT`로 다시 씀. Gate 시나리오 6개 추가 |
| [#12](https://github.com/5giran/loop-ad_decision/pull/12) | 문서 | 이 README |
| [#13](https://github.com/5giran/loop-ad_decision/pull/13) | 문서 | 사례 1에 고르지 않은 대안을, 이 절에 `app/decision`에서의 책임 범위를 보탬 |
| [#14](https://github.com/5giran/loop-ad_decision/pull/14) | 문서 | 사례 4의 서비스 검색 정책 서술을 코드에 맞게 고치고 ANN을 넣은 배경을 보탬. 본문의 실험 번호를 사례와 PR 번호로 풀어 씀 |
