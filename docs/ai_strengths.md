# AI 강점 참고 — 감독이 카드를 맡길 때

확인한 날짜: 2026-12-22 · 그때의 모델: Claude(Haiku 5.5 · Sonnet 5.6 · Opus 5.6), Codex(GPT-6 Luna · GPT-6.2 Sol · GPT-6.3 Astra), Muse(Spark 1.3 · Ember 1.1 · Wonder 1.0)

**평판은 임시 기본값이다.** 아래 `실적` 에 같은 종류 · 등급의 줄이 있으면 그것을 먼저 본다: 두 AI 이상이면 통과율이 높은 쪽(같으면 싼 쪽), 하나뿐이면 통과율이 80% 이상일 때 그대로, 낮으면 다음 순위. 사용자가 승인한 선택표는 늘 먼저다. 표에 없거나 `auto` 면 `--to auto`. 검증 카드는 강점과 상관없이 만든 AI 와 다른 회사.

| 종류 (`--kind`) | 일 | 먼저 | 다음 | 근거 |
|---|---|---|---|---|
| `code` | 요구와 완료 기준이 분명한 구현, 맡겨 두는 일 | Codex | Claude | 평판 [1][2] |
| `code` | 설계, 구조를 정하는 변경, 고칠 곳만 정밀하게 고치기 | Claude | Codex | 평판 [2] |
| `review` | 코드 리뷰, 놓친 결함 찾기 | Codex | Claude | 경험: T-0126 의 검증과 T-0127 의 리뷰 3번에서 실제 문제를 찾음 (Claude 와 견준 것은 아님). 평판 [1][2] |
| `verify` | 결과 검증 (만든 AI 가 Codex 가 아닐 때) | Codex | Claude | 경험: T-0117 의 같은 주장 10개에서 Codex 가 틀린 곳 2개와 놓친 결함 1개, Muse 는 1개 (1번씩) |
| `search` | 많은 문서 · 그림을 읽어 분류하고 뽑아내기 (`medium`) | Muse | auto | 회사 발표 [3] — Ember 1.1 만. `small` 은 다른 모델(Spark)이라 auto |
| `analysis` | 수학 · 수치 · 데이터 분석 | auto | | 차이 없음: FrontierMath 에서 Claude · GPT 최상위 모델이 91 ~ 95% [4] (Muse Wonder 는 82%) |
| `writing` | 글쓰기, 웹 화면 | auto | | 평가마다 1위가 다름 [5][6] |

**피할 일**
- Muse: 여러 단계를 스스로 이어 가는 긴 작업(예전 모델 Spark 1.1 의 시험에서 최하위권 [7]), 놓친 결함을 찾는 검증(위 T-0117).

**근거의 한계**: [1] ~ [7] 은 블로그 · 회사 발표 · 순위표이고 대부분 한두 판 전의 모델이나 최상위 모델 · 최대 강도 기준이다. 여기서 쓰는 등급에서도 같다는 보장은 없다. 경험도 몇 건뿐이다.

[1] composio.dev/content/claude-code-vs-openai-codex (GPT-5.6) · [2] dev.to "Claude Code vs Codex 2026: what 500 Reddit developers really think" (2026-03) ·
[3] eesel.ai/blog/meta-muse-ember-1-1 · [4] pydantic.dev/models/benchmarks/frontiermath · [5] hostinger.com/blog/ai-models-testing · [6] thomas-wiegold.com/blog/best-llm-frontend-design ·
[7] eesel.ai/blog/meta-muse-spark-11-review
