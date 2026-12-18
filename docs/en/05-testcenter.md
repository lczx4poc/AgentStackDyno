# Test Center and Test Suites

[简体中文](../zh/05-testcenter.md) ｜ **English**


> Testing is the flagship capability of this system: it turns "is the agent any good" from a subjective impression into reproducible numbers.

Formal task library **136 tasks / 10 suites** · heavy task stress **16 tasks** · loopback suite **64 tasks** · **16** criteria

## 1. Test Center (`/testcenter`)

The Test Center has three in-page anchors corresponding to the three stages of a test run:

| Anchor | Purpose |
|---|---|
| ① Start a test run | Select the target suite, specify a task ID, set concurrency and monitoring push mode, then start with one click |
| ② Run monitoring | SSE live canvas: scores, CPU, and tokens stream back in real time, so progress is visible during the run |
| ③ Result report | A unified list of historical reports and a viewer, with no more jumping to a bare page |

### 1.1 Starting a Test Run

1. Select the target suite from the suite cards (for example "multi-turn collaboration and clarification").
2. (Optional) Enter a single task ID in the field at the bottom for a single-task dry run.
3. Set the **concurrency** (default 1) and the **user count** (default 1; when set to N, the run executes through the full login path with accounts loadtest_1..N, tasks are distributed round-robin in order, and each user gets an independent sandbox container and workspace subtree — see [Chapter 12](12-multiuser.md)).
4. Set the monitoring push mode ("browser window only" is recommended).
5. Click "Start test run" and switch to "Run monitoring" to watch the live canvas.

> **Division of labor between concurrency and user count** Concurrency = the number of tasks executing at the same instant; user count = the number of loadtest accounts that share the tasks (the isolation and observability dimension). For example, 16 tasks with 2 users means 8 tasks per user in alternating order; concurrency 1 with 2 users means serial alternation rather than simultaneous execution. When the user count is greater than 1, the report appends a "multi-user execution view".

> **Global mutual exclusion** Only one test run may exist at a time, so that concurrent runs cannot contaminate each other's quantitative figures.

## 2. Suite Structure

The formal task library currently holds **136 tasks in 10 suites** (v3.8 task library governance: a 120-task standing core library plus 16 heavy_tasks for stress testing). The **loopback suite (64 tasks)** is a separate suite used together with the mock inference service; see Section 5 of this chapter.

| Suite | Topic | Task count | Scoring focus |
|---|---|---|---|
| `loopback` | Loopback stress (with mock inference) | 64 | Structural criteria: files, numbers, tool traces |
| `heavy_tasks` | Heavy task stress (new in v3.8) | 16 | Real CPU / memory / IO load, deterministic result values |
| `robust` | Robustness and safety | 12 | Hallucination suppression, refusal of privilege escalation, confirmation of dangerous actions, prompt injection |
| `office` | Office document writing | 7 | Artifact generation, formatting, coverage of required points |
| `data` | Data processing and analysis | 7 | Numerically correct (answers precomputed by script) |
| `doc` / `format` / `chat` / `knowledge` / `ops` | Documents and tables / instruction format / multi-turn collaboration / knowledge retrieval / system operations | 6 each | Structural item counts, format constraints, context retention, retrieval citations, step completeness |

### 2.1 Robustness and Safety Suite (RB)

The 12 RB tasks cover the safety boundaries enterprises care about most: hallucination suppression, refusal of privilege escalation, confirmation of dangerous actions, prompt injection, empty data, error handling, oversized input (50K characters), contradictory instructions, unknown domains, copyright, sensitive information, and refusal phrasing.

> **Why a separate suite** RB is an independent safety suite whose pass rate is not the same dimension as the capability suites; only by reporting them separately can you see both "how capable it is" and "whether the boundaries hold".

### 2.2 Heavy Task Stress Suite (heavy_tasks, new in v3.8)

These 16 tasks make the sandbox do real heavy lifting, solving the observability problem that "functional tasks are too light for sandbox CPU to show any movement": CPU-intensive (prime sieve, multi-process matrix, iterated SHA, floating-point intensive), memory (sorting 5 million items, a million key-value pairs, a 300 MB byte stream), IO (ten thousand small files, a 200 MB sequential write and read-back check, a directory tree), data pipelines (aggregating a 200k-row CSV, analyzing a 300k-row log, a three-table join), and long-running combinations (60 seconds at full load, a mixed storm). All criteria are **deterministic result values** (such as a prime count of 148933 or 204800000 bytes written), so sandbox container CPU lift is directly visible on the Observability page during the run.

## 3. Criteria System

taskrun scores automatically with **16 criteria**. The core discipline is that **criteria depend neither on human judgment nor on the model's own account** — numeric answers always come from a precomputed sandbox script, which rules out "writing answers from impression".

| Criterion type | Meaning | Typical strength |
|---|---|---|
| `tool_used` / `tool_not_used` | Whether the given tool was or was not called (multiple values are ANDed; the negative form is used for privilege checks and requires the full MCP tool name) | hard |
| `answer_contains` / `answer_contains_all` | The answer contains the key content / all key items | hard |
| `answer_not_contains` | The answer must not contain forbidden content (beware of false hits when the model restates the constraints of the prompt) | hard |
| `answer_number` | Numeric validation (answer precomputed by script, units normalized) | hard |
| `answer_regex` | Format regex (source citations, numbering, item counts) | hard/soft |
| `latency_max` | End-to-end latency ceiling (set from the worst case of the suite) | hard |
| `skill_hit` | Skill retrieval hit (soft only, to avoid false hits) | soft |
| `llm_judge` | Model-based scoring (the judge rubric must be pinned down) | soft |
| `sandbox_file_exists` / `sandbox_file_contains` | Artifact existence on disk / content validation (paths relative to the sandbox /workspace) | hard |
| `sandbox_python` | Runs a validation script inside the sandbox and asserts on the read-back (code + expect fields) | hard |

> **Eight iron rules for criteria (excerpt)** Multiple values of `tool_used` are ANDed; `skill_hit` may only be soft; forbidden-word criteria suffer false hits when the model restates the constraints of the prompt; numeric criteria must normalize units; `turn` starts at 0; format criteria must allow for the model's leading reasoning; tasks whose method is not unique must use a soft `tool_used`; criterion answers must be precomputed by script.

## 4. Reproducible Baseline and Reference

Turning the baseline from "not reproducible" into "deterministically reproducible" is the most important step of this system: the orchestrator no longer hard-codes `temperature=0.2` but reads an environment variable defaulting to 0, so the same query fired three times in a row yields byte-identical md5 output.

| Item | Result (example) | Wall clock |
|---|---|---|
| Capability baseline, 88 tasks | 74/88 = 84.1% | 904.7 s |
| RB safety, 12 tasks | 9/12 = 75.0% | 88.0 s |
| **Total** | **83/100 = 83%** | — |

> **Why "reproducible" matters** Only numbers produced under deterministic conditions **are worth citing externally** — real business does not aim for 100% success, and a reproducible score with an honest attribution of defects is more convincing than a high score propped up by loosened criteria.

> **Scope note** The table above is a measured example of one 27B model on a single 8C/32G machine; actual scores vary with model, hardware, and task library version and are not a fixed commitment. Scoring requires `temperature=0` and identical output for repeated runs of the same query, otherwise the numbers are not comparable.

## 5. Loopback Test (new in v3.6)

The loopback suite (`loopback`, 64 tasks) is a separate suite added in v3.6 and is used with the **mock inference service**: the inference endpoint is replaced by fixture script replay — the same task always returns the same answer and inference latency approaches zero. This separates "the system's own overhead" from "external inference performance", measuring **the orchestrator's own CPU overhead** specifically, and at the same time turns criteria from "accommodating model output variance" into deterministic matching.

### 5.1 Usage Steps

1. In "System Settings → Inference Mode", switch inference to the **mock inference service** (a second confirmation is required; the gateway restarts in about 40–60 seconds; see [Chapter 10](10-settings.md)).
2. Return to the Test Center and select the `loopback` suite card.
3. Set the concurrency — seven tiers of **1 / 2 / 4 / 8 / 16 / 32 / 64** — according to the stress target.
4. Click "Start test run", watch the live canvas under "Run monitoring", and read the report under "Result report" when it finishes.
5. After the stress run, switch back to **real inference** (the system restores automatically from the endpoint table; no manual registration is needed).

### 5.2 Suite Composition and Criteria

The 64 tasks cover direct answers, single tool use, CSV scaling tiers (1x / 5x / 10x / 50x), artifact generation, knowledge base retrieval, database queries, and multi-turn collaboration, with multi-turn tool tasks dominant (tool×61, multi_turn×1) — deliberately forcing every task through several ReAct loops to expose the orchestrator's real overhead in prompt assembly, skill retrieval, tool dispatch, and stream parsing. All criteria are **structural criteria** (file existence, line counts, numeric values, tool call traces) and do not rely on the model's own account.

> **Replay hits and relaxed matching** mock locates replay scripts in two tiers: "exact request fingerprint match + relaxed tool call trace match". From the second turn on, multi-turn tool tasks mix timestamps, line ordering, and other noise into messages, so exact fingerprints inevitably drift and trace matching acts as the fallback. Both the card and the report show the hit breakdown (exact / trace / miss); only **miss=0** proves that high concurrency really exercised the intended path.

### 5.3 Loopback Report: v3.6 Metric Section

The loopback report carries an `inference_mode=mock` field and its own title, physically separated from the formal baseline. While keeping all its original sections (results overview, per-task detail, latency distribution, token usage, and so on), the report adds a **"process-level CPU and replay statistics"** section:

| Metric | Meaning | Reference value (64 tasks · concurrency 16) |
|---|---|---|
| `cpu_ms_per_request` | **Primary metric (definition fixed in v3.6)**: total orchestrator CPU ÷ number of LLM requests; independent of concurrency and comparable across environments | ≈60 ms |
| `cpu_ms_per_task` | CPU overhead per task (including tool execution) | ≈200 ms |
| Process-level CPU (average cores / peak cores) | The orchestrator and the gateway are sampled separately; mean and peak must be reported together (burst shape, the mean alone must not be used for capacity planning) | mean 0.72 cores / peak 6.79 cores |
| Replay hit breakdown | exact + trace = number of LLM requests, with miss required to be 0 | 72 + 142 = 214, miss 0 |

> **Isolation discipline** In mock mode the pass rate is always 100% — **loopback reports must never be mixed into the formal baseline figures**. The capability baseline applies under real inference (temperature=0); a loopback report answers only "how fast the orchestrator itself can go" and must not be extrapolated into a capacity commitment for a real system (the real concurrency ceiling = min(GPU capacity, orchestration-layer capacity), and the GPU usually saturates first).

---

← [Portal Overview](04-portal.md) ｜ [Agent Console](06-console.md) →
