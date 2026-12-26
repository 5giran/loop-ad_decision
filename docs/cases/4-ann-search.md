# 사례 4. ANN 검색: 통과한 것과 통과하지 못한 것

## 배경: Exact로 시작했다가 규모 가정을 버리고 ANN을 넣었다

ANN은 팀 프로젝트 때 제가 쓰자고 주장해서 넣은 기술입니다. 처음에는 Exact로 구현했습니다. 매칭 한 번이 훑는 고객군이 run마다 몇 백 개 이하일 것이라 보았고, 그 규모에서 ANN은 과한 설계라고 판단했습니다. 프로젝트가 대용량 처리를 목표로 하면 훑는 고객군이 수천 개 이상으로 커진다고 보고 이 가정을 버렸습니다.

그래서 배정에 HNSW로 후보를 줄인 뒤 Exact로 다시 순위를 매기는 구조를 넣었습니다([upstream issue #119](https://github.com/krafton-jungle-project-4team/loop-ad_decision/issues/119), [upstream PR #123](https://github.com/krafton-jungle-project-4team/loop-ad_decision/pull/123)). 그 뒤 배정에는 고객군 검색이 확정한 스냅샷을 읽는 경로가 생겼고(사례 3), 그 고객군 검색에 사용자 수에 따라 Exact와 ANN을 나누는 경로를 넣었습니다([upstream PR #288](https://github.com/krafton-jungle-project-4team/loop-ad_decision/pull/288)).

아래 실험은 이 고객군 검색을 잰 것입니다.

## 문제: 전수 비교는 느리고 HNSW는 일부 사용자를 놓친다

고객군과 가까운 사용자를 찾는 검색은 64차원 행동 벡터의 코사인 거리로 순위를 매깁니다. 전수 비교(Exact)는 사용자 100만 명에서 p95가 113ms였습니다. pgvector의 HNSW 인덱스는 더 빠르지만 근사 검색이라 일부 사용자를 놓칩니다.

## 기준: 측정 전에 정했다

- Recall@K와 그 Wilson 하한이 둘 다 0.95 이상
- ANN p95가 Exact p95의 80% 이하
- 실제로 HNSW 인덱스를 쓴 실행 계획
- 디스크 spill과 OOM 없음

warm cache 상태(300회)와 PostgreSQL을 재시작한 직후(30회, OS의 디스크 캐시는 비우지 않음)를 따로 쟀습니다.

## 통과한 것: 사용자 100만 명의 후보 검색

상위 K명의 후보를 찾는 검색은 100만 명에서 후보 유형·K·HNSW 설정의 조합 네 개가 기준을 통과했습니다. 아래는 그중 대표 조합(`funnel_recovery`, K=500, `ef_search=200`)을 75만 명과 100만 명에서 확인한 결과입니다.

| 사용자 수 | 캐시 상태 | Exact p95 | HNSW p95 | 배율 | 판정 |
| ---: | --- | ---: | ---: | ---: | --- |
| 75만 | warm cache | 81.15ms | 7.73ms | 10.50배 | 참고(재시작 직후가 실패) |
| 75만 | 재시작 직후 | 80.38ms | 95.03ms | 0.85배 | 실패 |
| 100만 | warm cache | 113.20ms | 6.94ms | 16.31배 | 통과 |
| 100만 | 재시작 직후 | 131.03ms | 28.13ms | 4.66배 | 통과 |

두 크기 모두 Recall@500은 0.988, Wilson 하한은 0.9741이었습니다.

## 통과하지 못한 것: 75만 명의 재시작 직후와 전체 멤버 판정

**75만 명의 재시작 직후.** 75만 명에서는 재시작 직후에 HNSW가 Exact보다 느렸습니다. 그래서 "75만 명부터 빠르다"가 아니라 "100만 명에서 처음으로 두 조건을 모두 통과했다"로 기록했습니다.

**전체 멤버 판정.** 후보 검색이 아니라 고객군의 전체 멤버를 ANN으로 정하는 단계는 설정 46개를 시험했지만 사전 확인을 통과한 것이 없었습니다.

## 서비스에 바뀐 것은 없다

이 실험으로 서비스의 검색 정책을 바꾸지 않았습니다. 통과한 조합 네 개도 후보 유형과 K에 따라 설정이 달라서, 공통으로 쓸 설정을 정하지 못했습니다.

서비스는 실험 전부터 있던 경로를 그대로 씁니다(`app/analysis/audience_search.py`). 경로는 검색 대상 사용자 수로 나뉩니다.

- **5만 명 이하:** Exact로 찾습니다.
- **50만 명까지:** Exact 결과를 쓰면서 ANN 결과와 비교만 합니다.
- **50만 명 초과:** ANN으로 찾은 뒤 찾지 못한 사용자에서 표본을 뽑아 recall을 추정하고, 그 하한이 0.95에 못 미치면 Exact로 대체합니다.

## 측정 데이터와 보고서

측정 도중 메모리(RSS) 측정에 결함이 있던 1차 데이터는 무효로 하고 결론에서 뺐습니다. 최종 데이터는 약 11시간 동안 잰 5,687개 셀입니다. 보고서는 [performance-tests/ann-search/](../../performance-tests/ann-search/evidence/experiments/ann-efficiency-recovery-v1/report.md)에 있습니다([upstream PR #401](https://github.com/krafton-jungle-project-4team/loop-ad_decision/pull/401)).

---

[README로 돌아가기](../../README.md) · [이전: 사례 3. 100만 명 배치 시간의 99%는 검증 조회 하나였다](3-assignment-batch.md)
