# 증거 형식

`experiment-index.json`이 진입점이다. 실험마다 아래 파일이 있다.

| 파일 | 내용 |
| --- | --- |
| `report.md` | 가설, 시나리오, 판정 기준, 결과와 해석. 가설·시나리오·기준은 측정 전에 커밋한다 |
| `summary.json` | 판정, 변형별 집계, 환경, 한계, 출처 해시. 분석 스크립트가 쓴다 |
| `runs.csv` | 유효한 실행 하나당 한 행 |
| 그 밖의 CSV·SVG | 대표 실행의 시계열과 그 그림 |
| `superseded-runs.csv` | 측정 도구나 판정 기준의 결함 때문에 다시 측정한 경우, 먼저 잰 결과. 판정에는 쓰지 않는다 |
| `hang-diagnosis.txt` | API가 멈췄을 때 채취한 DB 세션과 Python 스택. 판정에는 쓰지 않는다 |
| `background-connections-diagnosis.txt` | 요청이 없을 때 API가 풀 밖에서 연 PostgreSQL 세션의 목록. 판정에는 쓰지 않는다 |
| `duplicate-burst-check.csv` | 실험 2의 버스트를 실험 3 뒤에 다시 실행한 결과. 버스트 하나당 한 행. 판정에는 쓰지 않는다 |
| `pool-recovery-check.csv` | 풀의 세션을 전부 끊은 뒤 첫 요청과 그다음 요청의 상태 코드와 응답 시간. 시도 하나당 한 행. 판정에는 쓰지 않는다 |

## 상태

| 값 | 뜻 |
| --- | --- |
| `passed` | 수정 전 코드는 기준을 못 맞췄고, 수정 후 코드는 모든 실행에서 맞췄다 |
| `no_issue_found` | 고치기 전의 코드가 이미 기준을 맞췄다. 고칠 것이 없으므로 수정하지 않는다 |
| `fix_incomplete` | 수정 후에도 기준을 못 맞춘 실행이 있다 |
| `issue_found` | 판정 대상 코드가 기준을 어겼고, 원인이 이 실험이 다루는 코드에 있다. 같은 단계에서 고치고 다시 측정한다 |
| `follow_up_required` | 저장된 데이터는 기준대로였지만 일부 요청이 실패했고, 그 원인이 뒤 실험의 대상이다. 이 실험에서는 고치지 않고 넘긴다 |
| `incomplete` | 유효 실행 수가 모자란다 |

어떤 결과가 어떤 상태가 되는지는 실험마다 보고서의 "결과 처리 규칙"에 측정 전에 적는다.

실패하거나 가설이 틀린 실험도 지우지 않고 그 상태로 남긴다.

## 주장 범위

모든 실험의 `claimScope`는 `local_single_node_before_after_only`다. 한 대의 로컬 머신에서 같은 조건으로 수정 전후를 비교한 결과이고, 운영 환경의 수치가 아니다.

## 출처를 따라가는 방법

`summary.json`은 세 가지를 기록한다.

- `sourceEvidence`: 커밋하지 않는 원본 파일(k6 raw points, 로그, `run.json`)의 경로·크기·SHA-256. 원본이 로컬에 있으면 `--verify-local-artifacts`로 대조한다.
- `harnessCommit`과 `measurementCode`: 측정할 때의 커밋과, 그 커밋에서 원본을 만든 파일들의 SHA-256.
- `derivedEvidence`: 함께 커밋한 CSV·SVG의 SHA-256.

`tools/validate_evidence.py`는 이 해시들을 확인하고, `summary.json`의 판정과 집계를 `runs.csv`에서 다시 계산해 비교한다. 다시 계산하는 코드는 분석 스크립트와 따로 작성했다. 판정 기준은 검증기 안에도 적혀 있어서, 측정 뒤에 기준을 느슨하게 바꾸면 검증이 실패한다.
