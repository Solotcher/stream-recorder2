# 에이전트 효율 도구 분석 — Ponytail · Graphify · Headroom (2026-11-10)

> **목적**: 사용자 문의 3종("포니테일, graphify, headroom 같은 것을 설치하면 효율적일지")을 우리 워크플로우(OpenCode + GLM-5.3-Flash via NVIDIA + Stream Recorder2 유지보수)에 적용해 평가한다.
> **방법**: skills.sh 생태계 검색(`npx skills find`) + GitHub 원본 저장소 직접 조회(README/INSTALL/API) + 공식 벤치 확인. 로컬 실측(설치 후 측정)은 아직 수행하지 않았으며, 수치는 전부 공식 자체 벤치임을 명시한다.

---

## 0. 요약 (결론 우선)

세 도구는 같은 "토큰 효율" 키워드를 공유하지만 **서로 다른 계층**을 다룬다. 조합이 아니라 선택이 필요하다.

| 도구 | 정체 (한 줄) | 계층 | 성숙도 | 우리 적합도 |
|---|---|---|---|---|
| **Ponytail** | "가장 게으른 시니어 개발자처럼 생각하게 만드는" 프롬프트 룰셋 — 코드를 덜 쓰게 강제 | **행동(프롬프트)** — 출력 토큰·코드량 절감 | 매우 높음 (GitHub 18.8만 스타, MIT, 스킬 12.3만 인스톨) | **높음 — 1순위** |
| **Graphify** | 코드베이스를 tree-sitter AST 기반 지식 그래프로 만들어 grep 대신 질의 | **탐색(입력)** — 파일 재읽기 토큰 절감 | 높음 (GitHub 14.5만 스타, YC S26, Apache-2.0/MIT) | **중상 — 2순위** |
| **Headroom** | 에이전트와 LLM 제공사 사이에 앉아 도구 출력·로그·파일을 압축하는 프록시/라이브러리 | **전송(프록시)** — 전 입출력 토큰 절감 | 중 (GitHub 7.9만 스타, Apache-2.0, 2026-01 생성 — 프로젝트 연령 10개월) | **낮음~중 — 지금은 보류 권고** |

> **주의**: 아래 모든 효과 수치(코드 -53%, 토큰 -45% 등)는 각 프로젝트의 **자체 벤치**이며, 벤치 환경은 대부분 Claude Code + Opus급 모델이다. 우리 환경(GLM-5.3-Flash)에서 동일 효과가 재현된다는 보장은 없다. 또한 flash급 저가 모델에서는 "비용 절감"보다 "컨텍스트 품질·코드 품질"이 실질 이득이다.

---

## 1. 각 도구 상세

### 1.1 Ponytail — 행동 계층 (출력 절감)

- **정체**: 하나의 프롬프트(`skills/ponytail/SKILL.md`)로 구성된 룰셋. "최소 계단(ladder)" 원칙 — 1) 이게 필요한가 → 2) 코드베이스에 이미 있나 → 3) 표준 라이브러리 → 4) 플랫폼 내장 → 5) 설치된 의존성 → 6) 한 줄로 되나 → 7) 그제서야 최소 구현. 검증·보안·접근성은 예외 없이 유지.
- **성숙도**: GitHub 187,600 스타 / 10,400 포크, MIT, 369 커밋. skills.sh에서 ponytail 123.4K + review 67.3K + audit 55.1K + debt 52.1K 인스톨. 한국어 README 제공.
- **공식 벤치** (Claude Code, Opus 5.5, 39개 태스크, 5회 반복, 실제 FastAPI+React 저장소 포함):
  - 코드량 **-53%**, 소요 시간 **-41%**, 비용 **-26%**, 출력 토큰 **-45%**
  - 위험 로직 테스트 동반률 **98%** (스킬 없이 68%), 자체 테스트가 심어둔 버그 66% 탐지 (없으면 46%)
- **OpenCode 공식 지원** (INSTALL.md 확인): `opencode plugin add @dietrichgebert/ponytail` — 매 턴 룰셋 주입 + `/ponytail lite|full|ultra|off` 레벨 명령. 제거도 한 줄.
- **우리 워크플로우와의 궁합**:
  - `PONYTAIL_SUBAGENT_MATCHER=explore|general`로 우리 subagent에도 룰 주입 가능 — 병렬 조사 워크플로우와 호환.
  - 이미 보유한 `andrej-karpathy` 스킬(과잉 엔지니어링 방지)과 철학이 겹치지만, ponytail은 "매 턴 강제 + 레벨 조절"이라 보완재로 유효. global `rules_coding.md`(클린코드)와 방향 일치 — 충돌 없음.
- **리스크**: "lazy" 성향이 과하면 필요한 기능을 덜 만들 수 있음 → `lite`로 시작해 조절. 제거 간단(`opencode plugin remove @dietrichgebert/ponytail`).

### 1.2 Graphify — 탐색 계층 (입력 절감)

- **정체**: 코드베이스(코드·문서·SQL 스키마·PDF까지)를 지식 그래프로 변환. 코드는 tree-sitter AST로 **로컬·결정적 파싱(LLM 불필요, 오프라인)**. `graphify query "질문"` / `path A B` / `explain 노드`로 grep 대신 질의. 산출물 3종: `graph.html`(시각화), `GRAPH_REPORT.md`, `graph.json`.
- **성숙도**: GitHub 145,000 스타, YC S26, Apache-2.0/MIT, 2,948 커밋, v8 브랜치. 텔레메트리 없음.
- **공식 벤치**: LOCOMO(n=300) recall@10 **0.497** (mem0 0.048, supermemory 0.149), 코드 전용 코퍼스는 **LLM 크레딧 0**. 그래프 빌드에 LLM 불필요(코드 한정).
- **설치**: PyPI 패키지명이 **`graphifyy` (y 두 개)** — 오타 시 가짜 패키지 설치 위험. `uv tool install graphifyy` 후 `graphify install`이 사용 중 어시스턴트를 자동 감지해 스킬 등록. Windows 지원(winget uv). Python 3.10+ (우리 3.11/3.14 충족).
- **OpenCode 지원**: "instruction-file 플랫폼"으로 분류 — AGENTS.md에 쿼리 우선 가이드 작성.
- **우리 프로젝트 효용**: 73개 py 파일 / 11.8k LOC 규모에서 grep+explore로도 탐색 가능하나, 반복 세션(유지보수·분석 보고서 작성)에서 파일 재읽기 토큰 절감 + `explain "recorder.py"`식 아키텍처 질의가 유용. 최근 대형 분석(다운로더 13개, Rust 전환)처럼 전수 조사 작업에서 이득이 큼.
- **리스크**: 코드 변경 시 그래프 갱신 필요(`graphify update .` 또는 git hook), `graphify-out/` 커밋 여부 결정 필요. 문서/PDF의 의미 추출만 LLM 백엔드 요구(코드는 불필요).

### 1.3 Headroom — 전송 계층 (프록시 압축)

- **정체**: 에이전트와 LLM 제공사 사이에서 도구 출력·로그·파일·RAG 청크를 **전송 전에 압축**하는 라이브러리+프록시+MCP. SmartCrusher(JSON), CodeCompressor(AST), 텍스트 압축기 구성. 출력 토큰도 다듬음(간결성 학습).
- **성숙도**: GitHub 79,240 스타 / 6,195 포크, Apache-2.0, 2026-01-07 생성(연령 10개월), 최종 push 2026-11-09(전일) — 매우 활발하나 **연령이 짧음**. 오픈 이슈 257.
- **공식 수치**: JSON 60~95% 절감, 코딩 에이전트 15~20%, 출력 절감 추정 31.7%(CI 27.7~35.7%).
- **우리 환경에서의 문제**:
  1. **프록시 삽입 필요** — OpenCode provider의 baseURL을 headroom 프록시로 재지정해야 함. `headroom wrap claude`는 Claude Code 전용이고, OpenCode + NVIDIA NIM(OpenAI 호환) 조합은 공식 문서에서 직접 지원 사례를 확인하지 못함.
  2. **캐시 정렬 설계가 Anthropic/OpenAI 기준** — NVIDIA 엔드포인트와의 스트리밍·tool-call 왜곡 여부 미검증. 프록시가 스트리밍을 건드리면 세션 전체 불안정화 가능.
  3. **모델 단가** — GLM-5.3-Flash는 flash급 저가 모델. Headroom의 비용 절감은 Claude/Opus급 고가 모델에서 체감이 크고, 저가 모델에서는 절감액이 작음.
  4. skills.sh의 headroom "스킬"들은 서드파티 래퍼(인스톨 74~507)라 신뢰도 낮음 — 공식은 CLI/MCP 설치 경로.
- **결론**: **지금은 보류 권고.** 모델을 Claude 등 고가 모델로 전환하거나, 토큰 비용이 실측으로 부담이 될 때 재평가.

---

## 2. 조합·충돌 분석

| 조합 | 판정 | 이유 |
|---|---|---|
| Ponytail + Graphify | **시너지** | 축이 다름(출력 vs 입력). ponytail은 코드를 덜 쓰게, graphify는 코드를 덜 읽게 함 |
| Ponytail + Headroom | 중복 | ponytail이 이미 출력 토큰을 줄임. headroom의 출력 다듬기와 역할 겹침 |
| Graphify + Headroom | 중복 | graphify가 입력 컨텍스트 자체를 줄이면 압축할 것도 줄어듦 |
| 3종 동시 설치 | **과도** | 계층 3개 전부 채울 필요 없음. 관리 비용 > 이득 |
| 설치 순서 | graphify 먼저 → ponytail | 둘 다 AGENTS.md에 지침을 쓰므로, graphify가 쓴 가이드를 먼저 확정하고 ponytail 플러그인을 나중에 얹어 경합을 최소화 |

---

## 3. 권고

1. **지금 설치 권고: Ponytail** — `opencode plugin add @dietrichgebert/ponytail`. 제로 의존성·제거 간단·OpenCode 공식 지원. `lite`로 시작.
2. **선택 설치: Graphify** — 분석/유지보수 세션이 잦아 탐색 토큰이 부담이면 설치. `uv tool install graphifyy` (y 두 개 주의) 후 `graphify install`.
3. **보류: Headroom** — 프록시 삽입이 필요하고 NVIDIA 엔드포인트 호환성이 미검증. 고가 모델 사용 시 재평가.
4. **검증 방법 (설치 후)**: 1주일간 동일 유형 태스크(버그 수정 1건 + 기능 추가 1건)를 설치 전/후로 수행해 코드 줄수·턴 수·토큰 사용량을 실측 비교. 공식 벤치 수치는 자체 벤치이므로 우리 환경 기준선이 필요.

---

## 4. 출처

- Ponytail: https://github.com/DietrichGebert/ponytail (README/INSTALL.md 직접 조회, 2026-11-10) — 벤치: benchmarks/results/2026-10-07-agentic.md
- Graphify: https://github.com/Graphify-Labs/graphify (README 직접 조회, 2026-11-10) — 벤치: BENCHMARKS.md, 공식 PyPI 패키지 `graphifyy`
- Headroom: https://github.com/headroomlabs-ai/headroom (README + GitHub API 직접 조회, 2026-11-10) — 스타 79,240 / 생성 2026-01-07 / push 2026-11-09
- skills.sh 인스톨 수치: `npx skills find ponytail|graphify|headroom` 실행 결과 (2026-11-10)

*본 보고서는 2026-11-10 기준이며, 세 도구 모두 빠르게 변하는 프로젝트이므로 도입 직전에 재확인할 것.*
