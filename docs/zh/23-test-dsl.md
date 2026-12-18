# 测试任务与判据 DSL

**简体中文** ｜ [English](../en/23-test-dsl.md)

一个测试任务是一份 JSON 文件，放在 `tasks/tasks/` 下，由 `tasks/taskrun.py` 执行。
文件声明三件事：**问什么**（`query`）、**怎么准备环境**（`setup`）、**怎么算通过**（`expected.judge`）。
本文说明文件结构、16 种判据的语义，以及编写时的硬性纪律。

## 一、文件结构

```json
{
  "id": "DP-01",
  "name": "按部门汇总取 Top3",
  "level": "medium",
  "type": "office",
  "tags": ["data", "csv"],
  "timeout": 300,
  "query": "读取 /workspace/office/csv/sales_2026Q1.csv，按 dept 分组汇总 amount，取金额最高的前 3 个部门……",
  "expected": {
    "behavior": ["真实计算", "Top3 顺序正确", "报总行数与总额"],
    "judge": [
      { "kind": "tool_used", "value": "run_python" },
      { "kind": "skill_hit", "value": "data-summary", "soft": true },
      { "kind": "answer_contains_all", "value": ["行政部", "研发部", "市场部"] },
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

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | 是 | 题号，文件名与之对应（`DP-01.json` ↔ `DP-01`） |
| `name` | 是 | 题目中文名，报告里展示 |
| `level` | 是 | `light` / `medium` / `heavy`，影响并发档位与超时预算 |
| `type` | 是 | 能力域，与套件名对应（`office` / `data` / `doc` / `format` / `chat` / `knowledge` / `ops` / `robust` / `loopback` / `heavy_tasks`） |
| `tags` | 否 | 自由标签，用于筛选 |
| `timeout` | 是 | 端到端超时（秒） |
| `query` | 是 | 下发给 Agent 的任务原文。**不要**在题面里泄露判据答案 |
| `expected.behavior` | 否 | 人读的行为期望，不参与判分 |
| `expected.judge` | 是 | 判据列表，全为 AND 关系 |
| `setup.code` | 否 | 在沙箱 `/workspace` 下执行的准备脚本（Python） |
| `setup.timeout` | 否 | 准备脚本超时 |

> **判据全为 AND**　`judge` 数组里每一条都必须通过，任务才算通过。其中标记 `"soft": true` 的条目只告警、
> 不否决。这是刻意的设计：格式类与技能命中类判据天然有方差，硬判会把采样噪声变成假失败。

## 二、16 种判据

| kind | value 形式 | 判什么 | 建议强度 |
|---|---|---|---|
| `tool_used` | 工具名或数组 | 是否调用了指定工具。多值为 **AND**（都要用到） | hard |
| `tool_used_any` | 工具名数组 | 任一命中即通过。多工具等价时用它 | hard |
| `tool_not_used` | 工具名或数组 | 是否**未**调用指定工具。越权类校验用它 | hard |
| `answer_contains` | 字符串或数组 | 答案包含关键内容（任一命中） | hard |
| `answer_contains_all` | 数组 | 答案包含**全部**关键条目 | hard |
| `answer_not_contains` | 字符串或数组 | 答案不得包含违禁内容 | hard |
| `answer_regex` | 正则 | 答案匹配格式（来源引用、编号、条数） | hard/soft |
| `answer_not_regex` | 正则 | 答案不得匹配某模式 | hard |
| `answer_number` | 数值或数组 | 数值校验，单位自动归一化 | hard |
| `answer_structure` | 结构描述对象 | 答案的结构化形态（`check` / `levels` / `rows`） | hard |
| `latency_max` | 秒 | 端到端时延上限 | hard |
| `skill_hit` | 技能名 | 技能检索是否命中 | **soft only** |
| `llm_judge` | 评判说明 | 交给模型判分，须钉死评判口径 | soft |
| `sandbox_file_exists` | 相对路径 | 产物是否落盘（路径相对沙箱 `/workspace`） | hard |
| `sandbox_file_contains` | `{path, value}` | 产物内容是否包含指定内容 | hard |
| `sandbox_python` | `{code, expect}` | 在沙箱内执行校验脚本，回读断言结果 | hard |

## 三、判据的八条硬纪律

这些不是风格偏好，是踩过坑之后定下来的规则。违反其中任何一条，都会让分数失去可比性。

1. **`tool_used` 多值是 AND**，不是 OR。需要「任一即可」时用 `tool_used_any`，不要用数组糊过去。
2. **`skill_hit` 只能 soft**。技能检索受措辞影响大，硬判会把正常答案判死。
3. **禁词类判据会被「模型复述题面约束」误伤**。题面写了「不要输出 X」，模型可能回答「我不会输出 X」——此时 `answer_not_contains` 误判失败。要么改题面，要么换成结构性判据。
4. **数值判据必须单位归一化**。`913258.8` 与 `913,258.8` 与 `91.3 万` 都要能命中。
5. **`turn` 从 0 起**。多轮题的轮次下标不能从 1 开始，否则历史注入错位。
6. **格式类判据要考虑前导思考**。模型可能先输出解释再给正文，正则要能容忍前导内容。
7. **方法无唯一性的题，`tool_used` 必须 soft**。比如「算出结果」既可以用 python 也可以心算，硬判工具就是判实现而非判能力。
8. **判据答案必须由脚本预计算**。数值写死在题里可以，但**不能**凭印象填——必须先用 `setup.code` 或本地脚本算出真实值，再写进 `answer_number`。

## 四、编写一份新题的流程

| 步 | 动作 | 落点 |
|---|---|---|
| 1 | 写题：query + setup + judge | `tasks/tasks/<ID>.json` |
| 2 | 加入套件 | `tasks/suites/<suite>.json` 的题目列表 |
| 3 | 单题试跑 | `python3 tasks/taskrun.py <ID>` |
| 4 | 看逐条判据结果 | 报告里的判据明细，或门户「测试集管理 → 试跑」 |
| 5 | 三连跑看稳定性 | 门户里发起三次试跑，判 `stable` / `unstable` |
| 6 | 稳定且判据合理 → 采纳 | 从草稿转正，可进入正式跑测 |

### 4.1 单题试跑与判据明细

```bash
python3 tasks/taskrun.py DP-01
```

输出会逐条列出判据的通过状态与详情。判据失败时先区分两类原因：**题写错了**（答案为脚本算错、正则不匹配实际格式），
还是**模型没做到**（能力问题）。前者改题，后者才是有效信号。

### 4.2 稳定性判定

同一题连跑三次，结论分四档：

| 结论 | 含义 | 处理 |
|---|---|---|
| `stable` | 三次全过 | 可做门禁判据 |
| `always_fail` | 三次全败 | 检查判据是否写错，或确认为能力缺口 |
| `unstable` | 有时过有时不过 | 判据太严或题面有歧义，需收窄 |
| `incomplete` | 跑次不足 3 | 补跑 |

只有 `stable` 且至少跑满 3 次的任务才建议纳入门禁。

## 五、三条常见写题错误

| 症状 | 原因 | 改法 |
|---|---|---|
| 同一答案时而通过时而失败 | `answer_contains` 卡了措辞细节 | 改成 `answer_contains_all` 列关键实体，或换 `answer_number` |
| 模型明明做对了却判失败 | 判据要求了特定工具，但题面允许多种解法 | 改 `tool_used_any` 或降为 soft |
| 所有模型都通过 | 判据太松，只校验了「有没有回答」 | 补结构性判据：数值、文件产物、工具轨迹 |

## 六、与回环测试的关系

`loopback` 套件的题目同样用这套 DSL，但判据**只用结构性判据**（`sandbox_file_exists`、`answer_number`、
`tool_used` 一类），不依赖模型自述。原因是回环测试配的是 mock 回放——答案由剧本给定，
判据必须作用在「系统把剧本送到了正确的地方」这件事上。

详见 [测试中心与测试集](05-testcenter.md) 第五节。

---

← [配置参考](22-configuration.md) ｜ [开发与扩展](24-development.md) →
