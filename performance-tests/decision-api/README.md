# Decision API 부하 실험

Decision API가 부하를 받을 때 어떻게 동작하는지 로컬에서 재현하고, 수정 전후를 같은 조건으로 비교한 실험 모음이다. 디렉터리 구조는 `performance-tests/ann-search/`와 같다.

| 경로 | 내용 |
| --- | --- |
| `k6/` | 부하 시나리오 |
| `compose.perf.yml` | 데모 스택(`compose.demo.yml`) 위에 덧씌우는 실험용 설정 |
| `tools/run_*.py` | 실험 실행. 원본은 저장소 최상위의 `artifacts/decision-api/`에 쌓인다(커밋하지 않음) |
| `tools/analyze_*.py` | 원본을 `evidence/`의 CSV·SVG·`summary.json`으로 바꾼다 |
| `tools/diagnose_*.py` | 원인을 보려고 한 번 채취하는 진단. 판정에는 쓰지 않는다 |
| `tools/check_*.py` | 수정 하나의 전후를 실제 스택에서 확인하는 짧은 실행. 판정에는 쓰지 않는다 |
| `tools/validate_evidence.py` | 커밋된 증거가 서로 맞는지 다시 계산해 확인한다 |
| `evidence/` | 커밋하는 결과. [형식 설명](evidence/README.md) |
| `artifacts/` | 커밋하지 않는 원본의 [경계 설명](artifacts/README.md) |

## 실험 목록

| 실험 | 질문 | 결과 |
| --- | --- | --- |
| [1. 이벤트 루프 블로킹](evidence/experiments/event-loop-blocking-v1/report.md) | 긴 배치 하나가 도는 동안 `/health`가 응답하는가 | `passed`. 배치 중 `/health` 최대 지연이 수정 전 105.1초(5회 중앙값)에서 수정 후 66.4ms로 줄었다. 배치 소요 시간은 그대로다(108.7초 → 107.9초) |
| [2. 동시 중복 run 생성](evidence/experiments/concurrent-duplicate-runs-v1/report.md) | 같은 run 생성 요청 10~200개가 동시에 와도 run 하나로 수렴하는가 | `follow_up_required`. 수정 후 코드는 20회 모두 run 하나로 수렴했다. 동시 200개에서는 매번 101개가 PostgreSQL 연결 한도 때문에 HTTP 500을 받았고, 이것은 실험 3으로 넘겼다. 수정 전 코드는 동시 50개부터 5회 모두 API 전체가 멈췄다 |
| [3. 커넥션 풀](evidence/experiments/connection-pool-v1/report.md) | 요청이 PostgreSQL 연결 한도(100)보다 많이 겹칠 때 실패하는가. 연결을 언제, 어디서 가져와야 하는가 | `passed`. 이전 코드는 가상 사용자 200명에서 run 생성 요청의 27.1%, 평가 요청의 44.3%가 실패했다(5회 중앙값). 연결을 첫 쿼리에서 크기 5인 풀에서 빌리게 한 뒤에는 실패가 없었고, 처리량은 이전 코드가 요청을 모두 처리한 셀에서 1.25~3.21배였다. 풀만 넣고 연결을 의존성에서 미리 빌리는 변형은 100명부터 처리량이 초당 1건 아래로 떨어졌다. 실험 2에서 101개가 500을 받던 동시 200개 버스트는 5회 모두 200개가 전부 200을 받았다 |
| [4. 배정 배치 프로파일](evidence/experiments/assignment-batch-profile-v1/report.md) | 배정 배치의 시간은 어느 단계가 쓰는가. 메모리는 사용자 수에 비례해 느는가. 트랜잭션은 얼마나 열려 있는가 | `passed`. 수정 전 코드는 사용자 1,000,000명의 배치에 13,910초(5회 중앙값, 3.86시간)가 걸렸고, 그 99.1%를 run에 묶인 스냅샷을 검증하는 조회 문장 하나가 썼다. PostgreSQL이 이 문장을 Nested Loop Anti Join으로 실행해 시간이 멤버 수의 제곱으로 늘었다. 문장을 `EXCEPT`로 다시 쓴 뒤 배치는 132초가 됐고(고친 문장은 배정 요청에서 9,167초 → 3.2초), DB에 남은 결과는 같았다. 메모리는 배정 대상 1명당 약 1.66KB로 사용자 수에 비례하고(1,000,000명에서 RSS 최대 1,144MiB), 트랜잭션은 요청 시간 전부 동안 열려 있다. 이 둘은 고치지 않았다 |

## 공통 측정 방법

- **실행마다 새 스택.** 매 실행은 컨테이너와 볼륨을 새로 만들고 끝나면 지운다. 앞 실행의 데이터나 캐시가 다음 실행에 남지 않는다.
- **커밋 단위 비교.** API 이미지는 작업 디렉터리가 아니라 지정한 커밋의 트리(`git archive`)로 빌드한다. 수정 전후 변형은 커밋 해시로 구분하고, 반복마다 두 변형을 번갈아 실행한다. 실험 4는 예외다. 고칠 방법을 고르는 규칙이 수정 전 측정의 중앙값을 쓰므로, 수정 전 측정을 모두 끝낸 뒤에 수정 후를 쟀다.
- **API 자원 제한.** API 컨테이너는 팀 dev 환경의 Fargate 태스크와 같은 1 vCPU, 2048 MiB로 제한한다. PostgreSQL과 ClickHouse는 기본 설정이다.
- **부하 도구.** k6(이미지 digest 고정)를 compose 네트워크 안에서 실행한다. 호스트 포트를 열지 않는다.
- **기준 먼저.** 가설, 판정 기준, 실행을 무효로 하는 규칙은 측정을 시작하기 전에 보고서에 써서 커밋한다. 검증기에도 같은 기준이 들어 있다.
- **반복.** 변형마다(실험 2는 변형과 동시 요청 수의 조합마다, 실험 3은 변형과 셀의 조합마다, 실험 4는 변형과 사용자 수의 조합마다) 유효한 실행 5회. 중앙값과 최소·최대를 함께 적는다.
- **다시 측정한 경우.** 측정 도구에 결함이 있었거나(실험 2) 판정 기준이 틀린 전제 위에 있었으면(실험 3) 결과를 본 뒤에 기준만 바꿔 다시 판정하지 않는다. 먼저 잰 결과를 원래 규칙대로 판정해 적고, 고친 내용을 보고서에 커밋한 다음, 전부 다시 측정한다. 먼저 잰 결과는 지우지 않고 보고서와 `superseded-runs.csv`에 남긴다.
- **주장 범위.** 한 대의 로컬 머신에서 한 수정 전후 비교다. 절대 시간은 운영 환경의 수치가 아니다.

## 큰 고객군을 만드는 방법

실험은 `scripts/demo/seed.py --fast-load`로 합성 고객군을 만든다. 계약 스키마의 지연 트리거 하나가 고객군 멤버 행마다 스냅샷 전체를 다시 세기 때문에, 이 옵션 없이는 seed의 COMMIT 시간이 사용자 수의 제곱에 가깝게 늘어난다. 옵션의 동작과 범위는 [docs/local-demo.md](../../docs/local-demo.md)에 적었다.

## 검증

```bash
# 커밋된 증거가 서로 맞는지 확인
python performance-tests/decision-api/tools/validate_evidence.py

# 원본이 로컬에 있으면 크기와 해시까지 대조
python performance-tests/decision-api/tools/validate_evidence.py --verify-local-artifacts

# 분석 코드와 검증기의 테스트
pytest -q tests/test_decision_api_*.py
```

## 다시 측정하기

Docker와 Python 3.11 이상만 있으면 된다. 다른 패키지는 쓰지 않는다.

```bash
# 실험 1: 변형마다 5회. 실행 한 번에 약 3분, 전체 약 30분
python performance-tests/decision-api/tools/run_event_loop_blocking.py \
  --variant before=a9ea3e0 --variant after=3615d5b --users 100000 --repetitions 5

# 원본을 증거로 변환. --harness-commit은 측정할 때의 HEAD
python performance-tests/decision-api/tools/analyze_event_loop_blocking.py \
  artifacts/decision-api/event-loop-blocking-v1 --harness-commit "$(git rev-parse HEAD)"

# 실험 2: 변형과 동시 요청 수(1, 10, 50, 200)의 조합마다 5회. 전체 약 40분
# 수정 전 코드가 멈추는 버스트는 120초를 기다린 뒤 끝난다
python performance-tests/decision-api/tools/run_duplicate_run_create.py \
  --variant before=a9ea3e0 --variant after=93e52d6 --repetitions 5

# 원본을 증거로 변환
python performance-tests/decision-api/tools/analyze_duplicate_run_create.py \
  artifacts/decision-api/concurrent-duplicate-runs-v1

# 수정 전 코드가 멈췄을 때의 DB 세션과 Python 스택을 채취 (판정에는 쓰지 않는다)
python performance-tests/decision-api/tools/diagnose_run_create_hang.py --ref a9ea3e0

# 실험 3: 변형 6개를 5회씩. 실행 한 번에 셀 8개(각 30초), 전체 약 3시간
# 변형은 이름=커밋[,pool=풀 크기]. c8e25dc는 병합하지 않은 비교용 브랜치
# perf/connection-pool-eager-checkout의 커밋이다
python performance-tests/decision-api/tools/run_connection_pool.py \
  --variant baseline=7c41961 --variant eager-pool-10=c8e25dc,pool=10 \
  --variant lazy-no-pool=4165bd9,pool=0 --variant pool-5=4165bd9,pool=5 \
  --variant pool-10=4165bd9,pool=10 --variant pool-20=4165bd9,pool=20 --repetitions 5

# 원본을 증거로 변환
python performance-tests/decision-api/tools/analyze_connection_pool.py \
  artifacts/decision-api/connection-pool-v1

# 요청이 없을 때 API가 풀 밖에서 여는 연결을 PostgreSQL 로그에서 읽는다 (판정에는 쓰지 않는다)
python performance-tests/decision-api/tools/diagnose_background_connections.py --ref 4165bd9 --pool-size 5

# 실험 2의 동시 200개 버스트를 풀이 있는 코드로 다시 실행 (판정에는 쓰지 않는다). 약 10분
# 결과를 증거에 넣으려면 analyze_connection_pool.py에 --burst-check <이 출력 디렉터리>를 준다
python performance-tests/decision-api/tools/run_duplicate_run_create.py \
  --variant main=7c41961 --variant pool-5=0865fab --levels 200 --repetitions 5 \
  --output artifacts/decision-api/connection-pool-v1-burst-check

# 풀의 세션을 전부 끊은 뒤 첫 요청을 수정 전후로 확인 (판정에는 쓰지 않는다). 약 3분
# 결과를 증거에 넣으려면 analyze_connection_pool.py에 --recovery-check <이 출력 디렉터리>를 준다
python performance-tests/decision-api/tools/check_pool_recovery.py \
  --variant before=a85a39c --variant after=0f0ec32 --trials 5

# 실험 4: 변형과 사용자 수(10만·50만·100만 명)의 조합마다 5회. 수정 전 코드는 100만 명 한 번에
# 약 3.9시간이라 수정 전 15회에 약 24시간이 걸린다. 노트북이면 전원을 연결하고 덮개를 열어 둔다.
# merged는 수정을 main과 합친 트리의 확인 실행이다 (판정에는 쓰지 않는다)
python performance-tests/decision-api/tools/run_assignment_batch_profile.py \
  --variant before=b28fa91 --variant after=10fad6e --variant merged=cf485c5 --repetitions 5

# 타이머의 비용: 10만 명에서 타이머 없이 5회
python performance-tests/decision-api/tools/run_assignment_batch_profile.py \
  --variant before-plain=b28fa91,timers=off --users 100000 --repetitions 5

# 실행 계획 진단 (판정에는 쓰지 않는다). 수정 전 코드는 10만 명, 수정 후보는 10만·50만 명에서
# 통계가 있는 상태(analyzed)와 없는 상태(none)로 한 번씩. 10fad6e는 EXCEPT 후보,
# 8f7f210은 병합하지 않은 count(*) 후보(브랜치 perf/assignment-batch-count-candidate)다
for statistics in analyzed none; do
  python performance-tests/decision-api/tools/diagnose_batch_plans.py --ref b28fa91 \
    --users 100000 --statistics "$statistics" --label before \
    --output artifacts/decision-api/assignment-batch-profile-v1-plans
  for users in 100000 500000; do
    python performance-tests/decision-api/tools/diagnose_batch_plans.py --ref 10fad6e \
      --users "$users" --statistics "$statistics" \
      --output artifacts/decision-api/assignment-batch-profile-v1-candidates/except
    python performance-tests/decision-api/tools/diagnose_batch_plans.py --ref 8f7f210 \
      --users "$users" --statistics "$statistics" \
      --output artifacts/decision-api/assignment-batch-profile-v1-candidates/count
  done
done

# 원본을 증거로 변환. --candidate는 이름, 그 후보 문장의 단계 이름, 진단 디렉터리.
# --plans는 보고서가 인용하는 실행 계획 파일(이름=파일)
plans=artifacts/decision-api/assignment-batch-profile-v1-plans
candidates=artifacts/decision-api/assignment-batch-profile-v1-candidates
python performance-tests/decision-api/tools/analyze_assignment_batch_profile.py \
  artifacts/decision-api/assignment-batch-profile-v1 \
  --after-stage "SELECT segment_audience_members #b431cb" \
  --candidate except "SELECT segment_audience_members #b431cb" "$candidates/except" \
  --candidate count "SELECT segment_audience_members #5390d7" "$candidates/count" \
  --plans before-analyzed-u0100000="$plans/before-analyzed-u0100000/plans.txt" \
  --plans before-none-u0100000="$plans/before-none-u0100000/plans.txt" \
  --plans except-none-u0100000="$candidates/except/plans-none-u0100000/plans.txt" \
  --plans count-none-u0100000="$candidates/count/plans-none-u0100000/plans.txt" \
  --plans except-analyzed-u0500000="$candidates/except/plans-analyzed-u0500000/plans.txt" \
  --plans except-none-u0500000="$candidates/except/plans-none-u0500000/plans.txt" \
  --plans count-none-u0500000="$candidates/count/plans-none-u0500000/plans.txt"
```

분석은 무효 규칙에 걸린 실행이 섞여 있으면 멈춘다. 그 실행 디렉터리를 `artifacts/decision-api/<실험>/invalid/`로 옮기고 `--first-repetition`으로 같은 번호를 다시 실행한다. 옮긴 실행은 `summary.json`의 `invalidRuns`에 사유와 함께 남는다. 실험 4는 측정 중에 머신이 멈춘 실행(메모리 표본 사이가 30초 넘게 벌어진 실행)도 같은 방식으로 무효 처리한다.
