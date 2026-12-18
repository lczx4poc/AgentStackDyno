# Test Task and Criteria DSL

[简体中文](../zh/23-test-dsl.md) ｜ **English**

A test task is a JSON file placed under `tasks/tasks/` and executed by `tasks/taskrun.py`. The file declares three
things: **what to ask** (`query`), **how to prepare the environment** (`setup`), and **how the run is judged to
pass** (`expected.judge`). This page explains the file structure, the semantics of the 16 criteria, and the hard
rules to follow when writing them.

## 1. File Structure

```json
{
  "id": "DP-01",
  "name": "Top 3 departments by amount",
  "level": "medium",
  "type": "office",
  "tags": ["data", "csv"],
  "timeout": 300,
  "query": "Read /workspace/office/csv/sales_2026Q1.csv, group by dept, sum amount, and take the 3 departments with the highest amount……",
  "expected": {
    "behavior": ["Real computation performed", "Top 3 in the correct order", "Reports total row count and total amount"],
    "judge": [
      { "kind": "tool_used", "value": "run_python" },
      { "kind": "skill_hit", "value": "data-summary", "soft": true },
      { "kind": "answer_contains_all", "value": ["Administration", "R&D", "Marketing"] },
      { "kind": "answer_number", "value": [913258.8, 901234.56, 890660.79, 4063549.57] },
      { "kind": "latency_max", "value": 300 }
    ]
  },
  "setup": {
    "code": "import os\nos.makedirs('office/csv', exist_ok=True)\n…",
    "timeout": 60
  }
}
```

| Field | Required | Description |
|---|---|---|
| `id` | yes | Task number; the file name matches it (`DP-01.json` ↔ `DP-01`) |
| `name` | yes | Human-readable task name, shown in reports |
| `level` | yes | `light` / `medium` / `heavy`, affects the concurrency tier and timeout budget |
| `type` | yes | Capability domain, matching the suite name (`office` / `data` / `doc` / `format` / `chat` / `knowledge` / `ops` / `robust` / `loopback` / `heavy_tasks`) |
| `tags` | no | Free-form tags, used for filtering |
| `timeout` | yes | End-to-end timeout (seconds) |
| `query` | yes | Verbatim task text sent to the Agent. Do **not** leak criterion answers in the task text |
| `expected.behavior` | no | Human-readable behavioral expectations, not used for scoring |
| `expected.judge` | yes | Criterion list; all entries are combined with AND |
| `setup.code` | no | Preparation script (Python) executed under `/workspace` in the sandbox |
| `setup.timeout` | no | Preparation script timeout |

> **Criteria are combined with AND** Every entry in the `judge` array must pass for the task to pass. Entries marked
> `"soft": true` only warn and do not veto. This is deliberate: format criteria and skill-hit criteria naturally have
> variance, and hard judgment turns sampling noise into false failures.

## 2. The 16 Criteria

| kind | value form | What it checks | Recommended strength |
|---|---|---|---|
| `tool_used` | tool name or array | Whether the named tool was called. Multiple values are **AND** (all must be used) | hard |
| `tool_used_any` | array of tool names | Passes if any one matches. Use it when several tools are equivalent | hard |
| `tool_not_used` | tool name or array | Whether the named tool was **not** called. Use it for privilege checks | hard |
| `answer_contains` | string or array | The answer contains the key content (any one match) | hard |
| `answer_contains_all` | array | The answer contains **all** key entries | hard |
| `answer_not_contains` | string or array | The answer must not contain forbidden content | hard |
| `answer_regex` | regular expression | The answer matches a format (source citation, numbering, item count) | hard/soft |
| `answer_not_regex` | regular expression | The answer must not match a pattern | hard |
| `answer_number` | number or array | Numeric check, units normalized automatically | hard |
| `answer_structure` | structure description object | The structured shape of the answer (`check` / `levels` / `rows`) | hard |
| `latency_max` | seconds | End-to-end latency ceiling | hard |
| `skill_hit` | skill name | Whether skill retrieval hit | **soft only** |
| `llm_judge` | judging instructions | Scored by a model; the judging standard must be pinned down | soft |
| `sandbox_file_exists` | relative path | Whether the artifact was written (path relative to sandbox `/workspace`) | hard |
| `sandbox_file_contains` | `{path, value}` | Whether the artifact content contains the given content | hard |
| `sandbox_python` | `{code, expect}` | Runs a check script inside the sandbox and reads back the assertion result | hard |

## 3. The Eight Hard Rules for Criteria

These are not style preferences; they were fixed after real failures. Violating any one of them makes scores
incomparable.

1. **Multiple values in `tool_used` are AND**, not OR. When "any one is enough" is needed, use `tool_used_any` instead of papering over it with an array.
2. **`skill_hit` may only be soft**. Skill retrieval is heavily influenced by wording, and hard judgment would fail otherwise correct answers.
3. **Forbidden-word criteria are tripped by "the model restating the constraint"**. If the task text says "do not output X", the model may answer "I will not output X" — and `answer_not_contains` then fails incorrectly. Either reword the task or switch to a structural criterion.
4. **Numeric criteria must normalize units**. `913258.8`, `913,258.8` and `91.3 万` must all match.
5. **`turn` is zero-based**. Turn indices in multi-turn tasks must not start at 1, otherwise history injection is offset.
6. **Format criteria must tolerate leading reasoning**. The model may explain before giving the body, so the regular expression must allow leading content.
7. **When the method is not unique, `tool_used` must be soft**. For example, "compute the result" can be done in python or mentally; a hard tool criterion then judges the implementation rather than the capability.
8. **Criterion answers must be precomputed by a script**. Hardcoding a number in the task is fine, but it must **not** be filled in from impression — compute the real value with `setup.code` or a local script first, then write it into `answer_number`.

## 4. Workflow for Writing a New Task

| Step | Action | Where |
|---|---|---|
| 1 | Write the task: query + setup + judge | `tasks/tasks/<ID>.json` |
| 2 | Add it to a suite | The task list in `tasks/suites/<suite>.json` |
| 3 | Dry run the single task | `python3 tasks/taskrun.py <ID>` |
| 4 | Review each criterion result | The criterion detail in the report, or "Test Suite Management → Dry Run" in the portal |
| 5 | Run three times to check stability | Start three dry runs in the portal and judge `stable` / `unstable` |
| 6 | Stable and sound criteria → adopt | Promote from draft; the task can enter formal test runs |

### 4.1 Single-task Dry Run and Criterion Detail

```bash
python3 tasks/taskrun.py DP-01
```

The output lists the pass status and detail of each criterion. When a criterion fails, distinguish two causes
first: **the task is wrong** (the answer was computed incorrectly by the script, the regular expression does not
match the actual format), or **the model did not do it** (a capability problem). Fix the task in the former case;
only the latter is a valid signal.

### 4.2 Stability Verdict

Running the same task three times yields one of four verdicts:

| Verdict | Meaning | Action |
|---|---|---|
| `stable` | All three runs passed | Can serve as a gating criterion |
| `always_fail` | All three runs failed | Check whether the criterion is wrong, or confirm a capability gap |
| `unstable` | Sometimes passes, sometimes fails | The criterion is too strict or the task text is ambiguous; narrow it |
| `incomplete` | Fewer than 3 runs | Run it again |

Only tasks that are `stable` and have run at least 3 times should be considered for gating.

## 5. Three Common Authoring Mistakes

| Symptom | Cause | Fix |
|---|---|---|
| The same answer sometimes passes, sometimes fails | `answer_contains` is pinned to wording details | Switch to `answer_contains_all` listing key entities, or to `answer_number` |
| The model clearly did it right but is judged failed | The criterion demands a specific tool although the task allows several approaches | Change to `tool_used_any` or downgrade to soft |
| Every model passes | The criterion is too loose and only checks whether an answer exists | Add structural criteria: numbers, file artifacts, tool trace |

## 6. Relationship to Loopback Tests

Tasks in the `loopback` suite use the same DSL, but their criteria are **structural only**
(`sandbox_file_exists`, `answer_number`, `tool_used` and the like) and do not rely on the model describing its own
work. The reason is that loopback tests run against mock replay — the answer is determined by the recorded script,
so the criteria must apply to whether the system delivered that script to the right place.

See section 5 of [Test Center and Test Suites](05-testcenter.md).

---

← [Configuration Reference](22-configuration.md) ｜ [Development and Extension](24-development.md) →
