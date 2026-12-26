# loop-ad Decision API

[![CI](https://github.com/5giran/loop-ad_decision/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/5giran/loop-ad_decision/actions/workflows/ci.yml)
[![Run Contract Gate](https://github.com/5giran/loop-ad_decision/actions/workflows/run-contract-gate.yml/badge.svg?branch=main)](https://github.com/5giran/loop-ad_decision/actions/workflows/run-contract-gate.yml)

숙박 프로모션의 고객군 분석, 콘텐츠 생성, 실험 배정, 성과 평가를 처리하는 FastAPI 서비스입니다. 크래프톤 정글 팀 프로젝트 [krafton-jungle-project-4team/loop-ad_decision](https://github.com/krafton-jungle-project-4team/loop-ad_decision)의 fork이고, 원본은 팀원 5명이 2026-06-25부터 07-25까지 함께 만들었습니다. 서비스 자체의 설명은 [docs/service-overview.md](docs/service-overview.md)에 있습니다.

이 README는 그중 **제가 한 일**을 다룹니다. 세 시기로 나뉩니다.

- **팀 프로젝트 기간.** 실행 생성·고객 배정·성과 평가·next-loop API가 있는 `app/decision`에 추가된 코드의 75%가 제 커밋입니다. 이 기간에 원본 저장소에 병합된 제 PR은 41개입니다.
- **팀 개발이 끝난 뒤.** 원본 저장소에서 혼자 작업을 이어 갔습니다. Run Contract Gate를 만들어 제 코드의 결함을 찾아 고쳤고(사례 1), ANN 검색 실험을 했습니다(사례 4). 병합된 PR은 11개입니다.
- **fork 이후.** 제가 만든 API가 부하를 받을 때 어떻게 동작하는지 로컬에서 재현했고, 측정으로 확인된 문제만 고쳤습니다. 모든 변경은 이 저장소의 [병합된 PR](https://github.com/5giran/loop-ad_decision/pulls?q=is%3Apr+is%3Amerged)로 남아 있습니다.

## 한눈에 보기

| 문제 | 한 일 | 측정 결과 |
| --- | --- | --- |
| [commit이 실패했는데 클라이언트는 HTTP 200을 받는다](#사례-1-성공-응답을-보낸-뒤에-commit이-실패한다) | 실제 PostgreSQL에서 API를 검증하는 도구(Run Contract Gate)를 만들어 결함을 재현하고 수정 | 수정 전: 200 응답 뒤 commit 실패. 수정 후: 500과 전체 rollback. 시나리오 27개와 제어 검사 54개가 PR마다 실행됨 |
| [배치 하나가 도는 동안 서버 전체가 응답하지 않는다](#사례-2-배치-하나가-서버-전체를-멈춘다) | 서비스 호출을 이벤트 루프 밖으로 옮김 | 배치 중 `/health` 최대 지연 105.1초 → 66.4ms |
| [동시 요청이 PostgreSQL 연결 한도를 넘으면 요청이 실패한다](#사례-2-배치-하나가-서버-전체를-멈춘다) | 요청이 첫 쿼리를 보낼 때 크기 5의 풀에서 연결을 빌리게 함 | 가상 사용자 200명에서 run 생성 오류율 27.13% → 0%, 처리량 54.0 → 161.3 req/s |
| [사용자 100만 명의 배정 배치가 3.86시간 걸린다](#사례-3-100만-명-배치-시간의-99는-검증-조회-하나였다) | 단계별로 재서 시간의 99%를 쓰는 검증 조회 문장 하나를 찾고, 그 문장의 결과를 고정하는 검증 시나리오를 먼저 추가한 뒤 다시 씀 | 배치 13,910초 → 132초, 고친 문장 9,167초 → 3.2초. DB에 남은 결과는 같음 |
| [사용자 100만 명에서 벡터 검색이 느리다](#사례-4-ann-검색-통과한-것과-통과하지-못한-것) | HNSW 인덱스 설정을 사전 기준으로 탐색 | 후보 검색 p95: Exact 113.20ms, HNSW 6.94ms(Recall@500 0.988). 고객군 전체 멤버 판정은 기준 미달. 서비스 설정은 바꾸지 않음 |

수치는 모두 한 대의 로컬 머신에서 같은 조건으로 잰 비교입니다. 위 네 줄은 수정 전후이고, 마지막 줄은 두 검색 방식의 비교입니다. 운영 환경의 수치가 아닙니다.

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

## 사례 1. 성공 응답을 보낸 뒤에 commit이 실패한다

**문제.** 광고 실험을 시작하는 run 생성 요청에서 PostgreSQL이 commit을 거절했는데도 클라이언트는 HTTP 200을 받았습니다. 기존 테스트는 가짜 연결로 검사해서, 실제 DB에 commit된 뒤의 상태를 확인하지 못했습니다.

**원인.** FastAPI는 `yield`를 쓰는 의존성의 정리 단계를 응답을 보낸 뒤에 실행하는데, commit이 그 단계에 있었습니다. 팀 프로젝트 때 제가 쓴 코드입니다.

**해결.** 실제 앱에 요청을 보내고 별도 연결로 DB를 다시 읽어 판정하는 Run Contract Gate를 만들어 결함을 재현했습니다. 그다음 응답을 보내기 전에 commit하도록 고쳤습니다([upstream PR #394](https://github.com/krafton-jungle-project-4team/loop-ad_decision/pull/394)). fake 테스트를 늘리는 방법은 실제 SQL, 제약, 트랜잭션 경계를 확인하지 못해서 고르지 않았습니다.

**결과.** 이제 commit이 실패하면 HTTP 500과 전체 rollback으로 끝납니다. fork에서는 같은 구조가 남은 엔드포인트 3개를 더 찾아 고쳤고([PR #8](https://github.com/5giran/loop-ad_decision/pull/8)), Gate는 `main` 대상 PR마다 시나리오 27개와 제어 검사 54개를 실행합니다.

**한계.** 고정한 스키마와 실행 환경에서의 동작만 보장합니다. 운영 환경의 실제 장애 여부는 확인하지 않았습니다.

→ [자세히: 고르지 않은 대안과 Gate가 결함을 찾은 과정](docs/cases/1-commit-after-response.md)

## 사례 2. 배치 하나가 서버 전체를 멈춘다

**문제.** 사용자 10만 명의 배정 배치가 도는 동안 `/health` 응답이 최대 105.1초 늦어졌습니다. `async def` 엔드포인트 5개가 DB를 기다리는 동기 코드를 직접 불러 이벤트 루프를 막았기 때문입니다. 팀 프로젝트 때 제가 쓴 코드입니다.

**해결 1: 이벤트 루프.** 서비스 호출을 `run_in_threadpool`로 넘겨 `/health` 최대 지연을 66.4ms로 줄였습니다([PR #5](https://github.com/5giran/loop-ad_decision/pull/5)). 배치 자체는 빨라지지 않았습니다. 이제 요청이 실제로 동시에 실행되므로 같은 run 생성 요청을 최대 200개씩 한꺼번에 보내 봤습니다. run은 항상 하나만 생겼지만, 200개 중 101개가 PostgreSQL 연결 한도에 걸려 실패했습니다([PR #6](https://github.com/5giran/loop-ad_decision/pull/6)).

**해결 2: 연결 한도.** 요청이 첫 쿼리를 보낼 때 크기 5의 풀에서 연결을 빌리게 했습니다([PR #7](https://github.com/5giran/loop-ad_decision/pull/7)). 아래는 가상 사용자 200명이 run 생성을 반복한 결과입니다.

| 변형 | 처리량 | 오류율 |
| --- | ---: | ---: |
| 이전 코드 | 54.0 req/s | 27.13% |
| 풀만 넣고 의존성에서 빌림 (버림) | 0.3 req/s | 82.76% |
| 풀에서, 첫 쿼리를 보낼 때 빌림 (선택) | 161.3 req/s | 0% |

풀만 넣으면 연결을 기다리는 요청이 워커 스레드를 붙잡고, 연결을 쥔 요청은 스레드를 얻지 못해 서로 멈춥니다.

**제가 새로 만든 문제.** 풀을 넣은 뒤에는 DB가 풀의 세션을 한꺼번에 끊으면 다음 첫 요청이 10초를 기다렸다가 503을 받았습니다. 이것도 찾아서 고쳤습니다([PR #10](https://github.com/5giran/loop-ad_decision/pull/10)).

**한계.** 부하 도구, API, DB가 한 대의 머신에서 돌았고, 풀 크기 5는 API 프로세스 하나에서 고른 값입니다.

→ [자세히: 동시 요청 50개에 서버가 멈춘 원인과 풀 크기를 고른 과정](docs/cases/2-blocking-event-loop.md)

## 사례 3. 100만 명 배치 시간의 99%는 검증 조회 하나였다

**문제.** 사용자 100만 명의 배정 배치가 3.86시간 걸렸습니다. 코드를 읽고 의심한 곳은 ClickHouse 읽기, 재정렬, insert였습니다. 단계별로 재 보니 시간의 99.1%를 검증 조회 문장 하나가 쓰고 있었습니다. 팀 프로젝트 때 제가 쓴 문장입니다.

**원인.** `NOT EXISTS`를 두 번 겹쳐 쓴 문장을 PostgreSQL이 Nested Loop Anti Join으로 실행했습니다. 비교 횟수가 멤버 수의 제곱으로 늘었습니다.

**해결.** 이 문장이 거부해야 하는 상태 여섯 가지를 Gate 시나리오로 먼저 고정한 뒤, 측정 전에 정한 규칙으로 후보 두 개를 비교했습니다. `count(*) = 0`으로 바꾼 후보는 통계가 없는 50만 명 실행에서 1,334.9초가 걸려 버렸습니다(수정 전 중앙값 1,083.0초). `EXCEPT`로 바꾼 후보는 모든 조건에서 2초 안에 끝나 이것을 골랐습니다([PR #11](https://github.com/5giran/loop-ad_decision/pull/11)).

**결과.** DB에 남은 배정 결과는 수정 전후가 같았습니다.

| 사용자 | 배치 시간: 수정 전 → 후 (5회 중앙값) |
| ---: | ---: |
| 10만 | 90.89초 → 12.34초 |
| 50만 | 3,311.4초 → 61.79초 |
| 100만 | 13,910.2초(3.86시간) → 132.2초 |

**한계.** 합성 데이터로, seed 직후 `ANALYZE`를 한 상태에서 쟀습니다. 메모리는 여전히 사용자 수에 비례해 늘고, 100만 명의 배정 트랜잭션은 107.2초 동안 열려 있습니다.

→ [자세히: 단계별 측정, 후보를 고른 규칙, 고치지 않은 것](docs/cases/3-assignment-batch.md)

## 사례 4. ANN 검색: 통과한 것과 통과하지 못한 것

**문제.** 고객군과 가까운 사용자를 찾는 벡터 검색은 전수 비교(Exact)로 하면 100만 명에서 p95가 113ms였습니다. HNSW 인덱스는 더 빠르지만 근사 검색(ANN)이라 일부 사용자를 놓칩니다. ANN은 팀 프로젝트 때 제가 쓰자고 주장해서 넣은 기술입니다.

**방법.** Recall과 그 Wilson 하한 0.95 이상, p95는 Exact의 80% 이하 같은 통과 기준을 측정 전에 정했습니다. warm cache 상태와 PostgreSQL을 재시작한 직후를 따로 쟀습니다.

**결과.** 상위 500명을 찾는 대표 조합입니다. 두 크기 모두 Recall@500은 0.988이었습니다.

| 사용자 수 | 캐시 상태 | Exact p95 | HNSW p95 | 판정 |
| ---: | --- | ---: | ---: | --- |
| 75만 | warm cache | 81.15ms | 7.73ms | 참고(재시작 직후가 실패) |
| 75만 | 재시작 직후 | 80.38ms | 95.03ms | 실패 |
| 100만 | warm cache | 113.20ms | 6.94ms | 통과 |
| 100만 | 재시작 직후 | 131.03ms | 28.13ms | 통과 |

**판단.** 고객군의 전체 멤버를 ANN으로 정하는 단계는 설정 46개를 시험했지만 사전 확인을 통과한 것이 없었습니다. 통과한 후보 검색 조합도 유형마다 설정이 달라서, 이 실험으로 서비스의 검색 정책을 바꾸지 않았습니다.

→ [자세히: ANN을 넣은 배경, 통과 기준, 서비스의 현재 검색 경로](docs/cases/4-ann-search.md)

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

원본 저장소의 fork 시점(`39b7237`)까지, 병합 커밋을 뺀 추가 줄 수를 git으로 센 값입니다. Run Contract Gate와 ANN 검색 실험의 두 행은 팀 개발이 끝난 뒤 혼자 만든 것입니다.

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
| [#9](https://github.com/5giran/loop-ad_decision/pull/9) | 리팩토링 | 3,000줄이 넘던 `app/decision/repositories.py`를 패키지로 분리(로직 변경 없음) |
| [#10](https://github.com/5giran/loop-ad_decision/pull/10) | 수정 | DB 세션이 전부 끊긴 뒤 첫 요청이 10초 뒤 503을 받던 풀 복구 문제 수정 |
| [#11](https://github.com/5giran/loop-ad_decision/pull/11) | 실험 4 | 배정 배치를 단계별로 프로파일링하고, 시간의 99%를 쓰던 검증 조회 문장을 `EXCEPT`로 다시 씀. Gate 시나리오 6개 추가 |
| [#12](https://github.com/5giran/loop-ad_decision/pull/12) | 문서 | 이 README |
| [#13](https://github.com/5giran/loop-ad_decision/pull/13) | 문서 | 사례 1에 고르지 않은 대안을, 이 절에 `app/decision`에서의 책임 범위를 보탬 |
| [#14](https://github.com/5giran/loop-ad_decision/pull/14) | 문서 | 사례 4의 서비스 검색 정책 서술을 코드에 맞게 고치고 ANN을 넣은 배경을 보탬. 본문의 실험 번호를 사례와 PR 번호로 풀어 씀. 사례 본문을 `docs/cases/`로 옮기고 README에는 요약을 둠 |
