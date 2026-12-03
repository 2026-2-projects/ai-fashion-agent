# AI 기반 개인 맞춤형 패션 에이전트

CLOMORI는 사용자 취향·보유 의류·날씨·일정을 활용해 코디를 추천하는 팀 프로젝트입니다. 로컬 앱은 기본값인 `mock`으로 실행하며, 학습한 Qwen3.5-4B LoRA v2의 데이터·노트북·평가 결과는 연구 자료로 보존합니다.

최종 발표는 2026년 12월 1일에 진행했습니다. 앱을 실행하려면 [백엔드 설치 안내](backend/README.md#4-로컬-준비)와 [프런트엔드 실행 안내](frontend/README.md#로컬-실행)를 따르세요.

## 프로젝트 개요

- **패션 모델**은 Qwen3.5-4B에 LoRA를 적용해 패션 추천(FR)과 도구 호출(TC)을 학습했습니다.
- **AI Agent:** 필요한 경우 사용자 옷장, 위치·날씨, 일정 등을 조회하는 Router + Tool Calling 구조를 지향합니다.
- **맞춤 추천:** 서비스 응답은 학습 데이터와 같은 **5개 LOOK 슬롯**을 제공합니다. LOOK 1~3은 일반 추천, LOOK 4~5는 실제 옷장 추천입니다. 사용자 제약이나 옷장 구성 부족으로 만들 수 없는 슬롯은 이유와 함께 `unavailable`로 표시합니다.

## 주요 기술

| 영역 | 기술 |
|---|---|
| AI 모델 | `unsloth/Qwen3.5-4B` + 패션 LoRA v2 어댑터 |
| 파인튜닝 | LoRA SFT. v2 학습 노트북은 베이스 모델을 16비트로 로드 |
| 백엔드 | Python, FastAPI |
| 데이터베이스 | PostgreSQL |
| 프론트엔드 | JavaScript, HTML, CSS |
| UI/UX | Figma |
| 위치·날씨·일정 연동 | Kakao Local API, 기상청 API, Google Calendar API(Read Only) |

## 연구 자료 선택

| 용도 | 학습 데이터 | 검증·테스트 자료 |
| --- | --- | --- |
| v1.1 파일럿 재검증 | 664건 (FR 415건, TC 249건) | 저장소에 있는 기존 검증 8건과 테스트 8건 |
| LoRA v2 학습·평가 기준 | v1.1에 200건을 추가한 864건 (FR 540건, TC 324건) | v2 매니페스트에 기록된 신규 검증 100건과 테스트 100건. 두 분할의 원본 JSONL은 저장소에 포함되지 않습니다. |

LoRA v2 실험에는 파일명이 `candidate`인 864건 학습본을 사용합니다. 파일의 SHA-256이 v2 매니페스트에서 `sha256` 아래 `train.jsonl`에 기록된 값과 일치합니다. 학습 노트북, 프롬프트, 도구 스키마와 기본 모델 비교 결과는 [v2 연구 폴더](fine-tuning/qwen35-lora-v2/)에 있습니다. [864건 학습본](data/processed/combined_864/train_864_candidate.jsonl) · [v2 매니페스트](fine-tuning/qwen35-lora-v2/configs/dataset_manifest.json) · [LoRA v2 모델 카드](fine-tuning/qwen35-lora-v2/README.md)

### v1.1 파일럿 구성

| 구분 | Train | Validation | Test |
|---|---:|---:|---:|
| Gold | 64 | 8 | 8 |
| Synthetic | 600 | 0 | 0 |
| **합계** | **664** | **8** | **8** |

- Train 분포: **FR 415건 / TC 249건**
- JSONL 레코드 형식: `messages`와 `tools` 필드 사용
- FR: 취향 중심·탐색형·보유 의류 기반 등 5가지 역할의 LOOK 후보를 포함
- TC: 도구 호출, 도구 응답, 최종 답변을 포함
- **우선 의미 검수 57건**: 사람이 확인하여 **승인 57 / 수정 필요 0 / 보류 0**으로 기록
- **자동 검사 통과**: SHA256, 데이터 수·분할, 출처 ID, JSON 구조, 도구 호출 연결, 옷장 ID, 동일 사용자 요청 중복 등

**검증 범위에 관한 주의:** 57건의 사람 검수는 **전체 664건 전수 검수와 다릅니다.** 또한 실제 Qwen3 채팅 템플릿·토크나이저의 학습 파이프라인 호환성은 학습 담당자가 별도 확인해야 합니다.

### 파일 안내

```text
data/releases/qwen3_fashion_664_v1_1/
├── train.jsonl                # 모델 학습용 (664건)
├── validation.jsonl           # 검증용 (8건)
├── test.jsonl                 # 최종 평가용 (8건)
├── train_provenance.jsonl     # 학습 데이터별 Gold/Synthetic 출처
├── manifest.json             # 분할·검증·해시 정보
├── priority_review_57.csv    # 사람 의미 검수 승인 기록
├── quality_report.json       # 품질 검증 상태
└── README.md                 # 데이터셋 상세 설명
```

세부 데이터 계약, 사용 주의사항 및 학습 담당자 인계 내용은 **[데이터셋 인계 문서](docs/DATASET_HANDOFF_V1_1.md)**를 참조하세요.

### 인계 전·학습 전 확인

저장소 루트에서 다음을 실행합니다.

```bash
python3 scripts/quality/verify_dataset_v1_1.py
```

검증 출력의 `PASS`는 명시된 자동 검사 항목을 통과했다는 의미입니다. 모델 학습 단계에서는 별도로 **Qwen3 채팅 템플릿 적용, TC 함수 인자 직렬화, 토크나이저 결과**를 확인해야 합니다.

## 프로젝트 디렉터리

```text
backend/                       # 백엔드 코드와 테스트
frontend/                      # 웹 화면과 선택형 로컬 프록시
fine-tuning/qwen35-lora-v2/    # LoRA v2 학습·평가 자료
data/
  releases/qwen3_fashion_664_v1_1/  # 664건 파일럿 학습본과 검증·테스트 세트
  gold/                        # Gold 원본 데이터 관련 자산
  synthetic/                   # Synthetic 생성 데이터 관련 자산
  processed/combined_864/      # LoRA v2 매니페스트와 대조한 864건 학습본
docs/                          # 설계·실험·데이터 인계 문서
scripts/
  db/                          # DB 증분 적용 보조 도구
  quality/                     # 품질 검사 스크립트
```

## Git 브랜치 전략

```text
main
└── develop
    └── feature/*
```

기능 브랜치에서 검증·리뷰를 거친 뒤 팀의 병합 정책에 따라 통합합니다.

## 이후 데이터 확장

Synthetic 데이터를 추가하더라도 **v1.1 데이터셋을 덮어쓰지 않고**, 별도의 후속 버전(v2 등)으로 관리합니다. 데이터 확장에 따른 성능 차이는 동일한 평가 조건에서 비교합니다.

## 상세 설계

Agent Architecture, Tool 구성, 전체 프로젝트 구조 등은 [프로젝트 상세 구조](docs/project-structure.md)를 참조하세요.

Agent Core의 구현과 모델 연결 방법은 [백엔드 인계 문서](backend/README.md)를 참조하세요.

**공개 릴리스 전 확인** — 디자인 PDF와 Figma 원본의 계정 화면에 쓰인 이메일을 공개 예시로 사용해도 되는지 디자인 담당자에게 확인합니다.
