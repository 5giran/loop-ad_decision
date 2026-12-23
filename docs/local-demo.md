# 로컬 데모 스택

API 키나 클라우드 계정 없이 Docker만으로 Decision API를 띄우고, 프로모션 하나가 run 생성 → 고객 배정 → 성과 평가를 거치는 과정을 실제 PostgreSQL·ClickHouse에서 실행합니다.

```bash
make demo-up           # 계약 스키마를 받아 검증하고 PostgreSQL·ClickHouse·API를 띄웁니다
make demo-seed         # 합성 프로모션 1개와 사용자 2,000명을 넣습니다
make demo-walkthrough  # API를 순서대로 호출하고 응답과 DB 행을 검사합니다
make demo-down         # 컨테이너와 데이터를 모두 지웁니다
```

필요한 것은 Docker(Compose v2)와 `make`입니다. 스키마 다운로드, seed, walkthrough는 모두 컨테이너 안에서 실행하므로 호스트에 Python을 설치하지 않아도 됩니다. API는 `http://localhost:8082`에 열리고, 두 DB는 호스트 포트를 열지 않습니다.

## walkthrough가 확인하는 것

`make demo-walkthrough`는 아래 단계를 실행하고 단계마다 기대한 값을 검사합니다. 하나라도 다르면 종료 코드 1로 끝나므로 CI의 `Demo stack smoke` job이 같은 명령을 그대로 씁니다.

| 단계 | 요청 | 확인하는 것 |
| --- | --- | --- |
| 1 | `GET /health` | API가 떴는지 |
| 2 | `POST /decision/v1/promotions/{promotion_id}/runs` | run 1개와 고객군마다 ad experiment 1개가 생기는지 |
| 3 | 같은 요청을 `segment_ids` 순서를 바꾸고 하나를 중복해 다시 전송 | 두 번째 run을 만들지 않고 같은 run과 같은 ad experiment를 돌려주는지 |
| 4 | `POST /decision/v1/promotion-runs/{promotion_run_id}/segment-assignments/build` | 고객군 스냅샷의 사용자가 모두 배정되는지 |
| 5 | 같은 build 요청 반복, 이어서 다른 실험 설계로 요청 | 반복은 같은 execution을 돌려주고, 설계를 바꾼 요청은 409 `experiment_design_conflict`로 거절되는지 |
| 6 | `POST /decision/v1/promotion-runs/{promotion_run_id}/evaluate` (이벤트 없음) | 판정 대신 `insufficient_data`를 돌려주는지 |
| 7 | 합성 반응 이벤트를 ClickHouse `raw_events`에 삽입 | (API 호출 아님) |
| 8 | 같은 evaluate 요청 | 고객군별 분자·분모가 넣은 이벤트 수와 같은지, 목표를 넘긴 고객군과 못 넘긴 고객군이 구분되는지, run이 `partial_goal_met`과 `next_loop_required: true`가 되는지 |
| 9 | PostgreSQL 행 수 조회 | 요청을 여러 번 보냈어도 `promotion_runs` 1행, `ad_experiments` 2행, `segment_assignment_executions` 1행, 배정은 사용자당 1행인지 |

두 번 실행해도 통과합니다. 두 번째 실행에서는 이벤트가 이미 있으므로 6단계를 건너뛰고 7단계는 아무것도 넣지 않습니다.

## 실제인 것과 합성인 것

**실제:** API 코드, SQL, 트랜잭션 처리는 운영과 같은 코드입니다. 스키마는 팀의 Data Source Contract 저장소가 정의한 PostgreSQL DDL과 ClickHouse DDL(materialized view 포함)을 그대로 적용합니다.

**합성:** 데이터는 전부 만든 값입니다. 실제 사용자, 호텔, 자격 증명은 없습니다.

- `scripts/demo/seed.py`는 run 생성 직전의 상태를 기록합니다. 운영에서는 분석 단계와 콘텐츠 생성 단계가 이 행들을 만듭니다. 행의 모양은 Run Contract Gate가 검증에 쓰는 seed(`tests/run_contract_gate/seed.py`)를 따랐고, 최종 고객군 스냅샷과 배분 계획은 손으로 쓰지 않고 운영 코드(`PostgresAudienceAllocationRepository.confirm_selection`)를 호출해 만듭니다.
- `scripts/demo/simulate_events.py`는 SDK와 이벤트 수집기 대신 클릭·탐색·예약 이벤트를 `raw_events`에 직접 넣습니다. 평가 쿼리가 읽는 `promotion_touch_events`와 `booking_outcome_events`는 계약 스키마의 materialized view가 채웁니다. 이벤트는 계약 저장소의 로컬 fixture와 같은 `source='fixture'`로 넣으므로, 평가 결과는 수집 이벤트가 아니라 시연 데이터로 표시됩니다.
- 이벤트 수는 고정 규칙으로 정합니다. 배정된 사용자의 30%가 클릭하고, 그중 첫 고객군은 15%, 나머지는 4%가 예약을 완료합니다. seed의 목표 예약 전환율이 10%이므로 한 고객군은 목표를 넘고 다른 하나는 넘지 못합니다.

## 데모에 없는 것

| 기능 | 없는 이유 |
| --- | --- |
| 고객군 분석 API | ClickHouse에 실제 규모의 행동 로그가 있어야 하고 LLM 호출이 들어갑니다 |
| 콘텐츠 생성 | OpenAI·Gemini API 키와 S3 버킷이 필요합니다 |
| next-loop 생성 | 실패한 고객군의 콘텐츠를 다시 생성하므로 콘텐츠 생성에 의존합니다 |
| 광고 노출 | Dashboard 저장소의 역할입니다. 이 서비스는 배정 결과를 DB에 써 두기만 합니다 |

`compose.demo.yml`의 OpenAI·Gemini·S3 값은 기동 시 설정 검사를 통과하기 위한 자리 표시 값이며, 데모가 실행하는 경로에서는 쓰이지 않습니다.

## 스키마를 저장소에 복사하지 않는 이유

이 서비스는 스키마를 소유하지 않습니다. 스키마는 팀의 공개 저장소 `loop-ad_data-source_contract`에 있고, 이 저장소에 복사해 두면 원본과 어긋나도 알 수 없습니다. 기존 테스트(`tests/test_generation_contract.py`의 `test_service_repo_does_not_duplicate_data_source_schema`)도 작업 폴더에 `schema.sql`이 있으면 실패합니다.

그래서 `compose.demo.yml`의 `contract-schema` 컨테이너가 DB보다 먼저 한 번 실행됩니다. 이 컨테이너는 `scripts/demo/fetch_contract_schema.py`로 고정한 커밋의 두 파일을 받아 SHA-256을 확인한 뒤 Docker 볼륨에 씁니다. 두 DB는 이 볼륨을 초기화 스크립트 폴더로 읽습니다. 해시가 다르면 파일을 쓰지 않고 종료 코드 1로 끝나며, 그러면 DB가 뜨지 않습니다. 작업 폴더에는 아무것도 남지 않고 `make demo-down`이 볼륨까지 지웁니다.

고정한 값은 Run Contract Gate와 같습니다. `tests/test_demo_stack.py`가 아래 세 가지를 Gate의 기준 기록(`tests/fixtures/run_contract_gate/baseline/provenance.json`)과 비교하므로, 한쪽만 바뀌면 테스트가 실패합니다.

| 항목 | 값 |
| --- | --- |
| Contract 커밋 | `0ec2cef0290f4659ad21ccc1dd2a20df2801ff50` |
| PostgreSQL DDL SHA-256 | `bad4948fe47485e7508a3cd389e9db84fdda3edfed4a1f4883b03554bcb38691` |
| PostgreSQL 이미지 | `pgvector/pgvector:0.8.0-pg16@sha256:a132765e…` |

ClickHouse는 계약 저장소의 compose 파일과 같은 `clickhouse/clickhouse-server:26.3.13.31`을 씁니다. ClickHouse DDL의 SHA-256(`c1035c27…`)은 이 데모에서 처음 고정한 값이며 Gate는 ClickHouse를 검증하지 않습니다.

## 직접 호출해 보기

`make demo-seed`까지 실행한 뒤 호스트에서 바로 호출할 수 있습니다.

```bash
curl -s -X POST http://localhost:8082/decision/v1/promotions/demo_promotion/runs \
  -H 'Content-Type: application/json' \
  -d '{"analysis_id":"demo_analysis","generation_id":"demo_generation","segment_ids":["demo_segment_a","demo_segment_b"],"loop_count":1}'
```

응답의 `promotion_run_id`로 배정과 평가를 호출합니다.

```bash
curl -s -X POST http://localhost:8082/decision/v1/promotion-runs/<promotion_run_id>/segment-assignments/build \
  -H 'Content-Type: application/json' -d '{}'

curl -s -X POST http://localhost:8082/decision/v1/promotion-runs/<promotion_run_id>/evaluate \
  -H 'Content-Type: application/json' -d '{}'
```

DB를 직접 보려면 컨테이너 안의 클라이언트를 씁니다.

```bash
docker compose -f compose.demo.yml exec postgres psql -U loopad -d loopad \
  -c 'SELECT promotion_run_id, status FROM promotion_runs'

docker compose -f compose.demo.yml exec clickhouse clickhouse-client \
  --user loopad_app --password loopad_local_password \
  --query 'SELECT event_name, count() FROM loopad.raw_events GROUP BY event_name'
```

## 사용자 수 바꾸기

```bash
make demo-down
make demo-up
make demo-seed USERS=100000
```

seed는 프로젝트가 이미 있으면 아무것도 하지 않으므로, 규모를 바꾸려면 `make demo-down`으로 먼저 지웁니다. 사용자는 세 고객군에 고르게 나뉘고 walkthrough는 그중 두 고객군을 씁니다.

사용자가 수만 명을 넘으면 `SEED_ARGS=--fast-load`를 붙입니다.

```bash
make demo-seed USERS=100000 SEED_ARGS=--fast-load
```

계약 스키마는 최종 고객군 스냅샷을 지연 트리거(`trg_validate_final_audience_member`)로 검증합니다. 이 트리거는 멤버 행마다 한 번씩 실행되고, 실행될 때마다 스냅샷 전체를 다시 셉니다. 그래서 seed의 COMMIT 시간이 사용자 수의 제곱에 가깝게 늘어납니다. `--fast-load`는 seed 트랜잭션 안에서 이 트리거 하나만 끄고, 트리거가 부르는 것과 같은 검증 함수(`assert_final_audience_snapshot`)를 스냅샷마다 한 번 호출합니다. 외래 키와 나머지 트리거는 그대로 동작합니다. 이 옵션은 seed에만 적용되며 API가 실행하는 경로의 트리거는 건드리지 않습니다.

## 한계

- 한 대의 로컬 머신에서 도는 단일 노드 구성입니다. 여기서 본 응답 시간은 운영 수치가 아닙니다.
- 배정은 고객군 스냅샷을 읽는 경로(`assignment_mode: analysis_snapshot`)만 실행합니다. seed가 `segment_audience.v1` 계약의 스냅샷을 만들기 때문에 이 경로가 선택됩니다. ClickHouse의 사용자 행동 벡터를 페이지 단위로 읽어 매칭하는 경로는 실행되지 않고, seed도 그 벡터를 넣지 않습니다.
- 실험 설계는 기본값인 `all_treatment`로 배정합니다. `randomized_holdout`은 5단계에서 거절되는 요청으로만 등장합니다.
