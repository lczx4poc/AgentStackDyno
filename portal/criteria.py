"""4.2c-2 判据起草器（纯规则，零模型调用）。

从试跑档案里提取候选判据，只用现有十类判据 DSL，不新造类型。

设计原则
--------
1. **纯规则**：可解释、确定性、可复现 —— 三连跑稳定性检测若引入模型起草，
   起草器本身就成了噪声源。
2. **带出处**：每条候选判据标 source（来自第几次试跑的哪个字段）与
   confidence（0~1），供人快速判断该不该勾。
3. **不自动生效**：本模块只产草稿，写回题目必须由人在页面上逐条确认
   （路线图硬约束：机器起草、人拍板）。
4. **宁可少产，不产假绿**：拿不准的一律降置信度或不产。历史上
   `answer_number` 因模型写成字符串而空转必通过的教训就出在这里。

候选来源
--------
| 规则 | 判据 kind | 依据 |
|---|---|---|
| 工具序列 | tool_used | 多次试跑都出现过的工具（AND 语义，仅对稳定集使用） |
| 写文件 | sandbox_file_exists | trace 里写类工具的 path 参数 |
| 数量陈述 | answer_number | 答案里「N 条/N 个/...」的带单位数字 |
| 表格 | answer_structure(table) | 答案里存在 markdown 表格 |
| 字数约束 | answer_structure(wordcount) | 题目 query 里的「不超过 N 字」等自然语言 |
| 实体 | answer_contains | 答案里出现、题面没出现的路径/标识符/引号文本 |
"""
import json
import re

# 写类工具的路径参数名（覆盖 mcp_ssh_* / write_file / create_file 等）
_WRITE_HINT = ("write", "create", "edit", "save", "put", "upload", "append")
_PATH_KEYS = ("path", "file_path", "filepath", "filename", "file", "target",
              "target_path", "dest")

# 「N 条 / 3 个 / 12.5 MB」这类带单位的数量陈述
_NUM_CTX = re.compile(
    r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)\s*(条|个|行|次|笔|项|台|份|张|秒|毫秒|"
    r"MB|GB|KB|B|%|人|天|小时|分钟)")

# 明确的长度约束（题目侧自然语言 → 字数判据）
# 注意 "少于" 前不能是 "不"，否则「不少于 60 字」（下限）会被判成上限
_LEN_MAX = re.compile(r"(?:不超过|不多于|(?<!不)少于|控制在|限制在|上限)\s*(\d{1,4})\s*(?:个)?字")
_LEN_MAX2 = re.compile(r"(\d{1,4})\s*字以内")
_LEN_MIN = re.compile(r"(?:不少于|至少|不低于)\s*(\d{1,4})\s*(?:个)?字")

_WS_PATH = re.compile(r"/workspace/[\w./-]{2,110}")

_PATHISH = re.compile(r"(?:/[\w.–-]+){2,}|[\w.-]+\.(?:md|json|txt|csv|log|py|sh|ya?ml|html)")
_IDENTISH = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b|\b[a-zA-Z]+[-_]?\d{2,}\b")
# 只认明确引用；markdown 强调 *...* 常是整句（如 *总错误条数：20*），作子串判据过严
_QUOTED = re.compile(r"「([^」]{2,20})」|『([^』]{2,20})』")

_KIND_ORDER = {"tool_used": 0, "sandbox_file_exists": 1, "answer_number": 2,
               "answer_structure": 3, "answer_contains": 4}


def _norm(s):
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _uniq(seq):
    out, seen = [], set()
    for x in seq:
        k = json.dumps(x, ensure_ascii=False, sort_keys=True) if isinstance(x, dict) else str(x)
        if k in seen:
            continue
        seen.add(k)
        out.append(x)
    return out


# ---------------- 规则：工具序列 ----------------
def _rule_tools(runs):
    """多次试跑共同出现的工具 → tool_used（AND 语义，只对稳定集使用）。"""
    out = []
    if not runs:
        return out
    per_run = [set(str(t) for t in (r.get("tools") or []) if t) for r in runs]
    if len(per_run) == 1:
        core, conf = sorted(per_run[0]), 0.6
        why = "最近一次试跑用到的工具（AND 语义：一个都不能缺）"
    else:
        core = sorted(set.intersection(*per_run)) if per_run else []
        conf = 0.85 if core else 0.0
        why = "%d 次试跑都用到（AND 语义：模型换一条路径就会挂，建议只保留必需工具）" % len(per_run)
    if core:
        out.append({"kind": "tool_used", "value": core, "confidence": conf,
                    "source": "试跑工具轨迹", "why": why, "review": conf < 0.7})
    # 出现过但不是每次都出现的工具：给一条 any，让人自行取舍
    if len(per_run) > 1:
        ever = sorted(set().union(*per_run))
        extra = [t for t in ever if t not in core]
        if extra:
            out.append({"kind": "tool_used_any", "value": extra, "confidence": 0.4,
                        "source": "试跑工具轨迹",
                        "why": "仅部分试跑用到，稳定性待确认", "review": True})
    return out


# ---------------- 规则：写文件路径 ----------------
def _collect_paths(run, task):
    """从 trace 的 AI 工具调用参数里收集写文件路径（去 /workspace 前缀）。

    注意：**不过滤题面里出现过的路径**。题目要求「把结果写到 out/report.md」时，
    这个路径恰恰是最该验证的目标；而只从写类工具的参数取，天然排除了输入文件。
    """
    paths = []
    for step in (run.get("trace") or []):
        if not isinstance(step, dict) or step.get("t") != "ai":
            continue
        for c in (step.get("calls") or []):
            name = str(c.get("name") or "").lower()
            if not any(h in name for h in _WRITE_HINT):
                continue
            args = c.get("args") or {}
            if not isinstance(args, dict):
                continue
            for k in _PATH_KEYS:
                v = args.get(k)
                if isinstance(v, str) and v.strip():
                    p = _norm(v).replace("/workspace/", "").lstrip("/")
                    if 2 < len(p) <= 120:
                        paths.append(p)
                    break
    # 兜底：编排器回传的 AI 消息不带 tool_calls（参数在编排器内部已消费），
    # 只能从写类工具的执行结果里认路径，如 "wrote /workspace/out/r.md"。
    for step in (run.get("trace") or []):
        if not isinstance(step, dict) or step.get("t") != "tool":
            continue
        if not any(h in str(step.get("name") or "").lower() for h in _WRITE_HINT):
            continue
        for m in _WS_PATH.finditer(str(step.get("content") or "")):
            p = _norm(m.group(0)).replace("/workspace/", "").lstrip("/")
            if 2 < len(p) <= 120 and not p.startswith("opt/agentstack/workspace"):
                paths.append(p)
    return paths


def _rule_files(runs, task):
    out = []
    if not runs:
        return out
    per = [_collect_paths(r, task) for r in runs]
    counter = {}
    for lst in per:
        for p in set(lst):
            counter[p] = counter.get(p, 0) + 1
    if not counter:
        return out
    n = len(per)
    for p, c in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[:4]:
        conf = 0.85 if c == n else (0.6 if c * 2 >= n else 0.35)
        out.append({"kind": "sandbox_file_exists", "value": p, "confidence": conf,
                    "source": "写工具调用参数",
                    "why": ("%d/%d 次试跑写下该文件" % (c, n)) if n > 1 else "试跑写下该文件",
                    "review": conf < 0.7})
    return out


# ---------------- 规则：数量陈述 ----------------
def _collect_numbers(run):
    ans = str(run.get("answer") or run.get("answer_head") or "")
    got = []
    for m in _NUM_CTX.finditer(ans):
        raw = m.group(1).replace(",", "")
        try:
            v = float(raw)
        except ValueError:
            continue
        if v in (0.0, 1.0):          # 0/1 太泛，任何答案都含，不作判据
            continue
        got.append(v)
    # 去重保值、上限 5
    vals, seen = [], set()
    for v in got:
        if v in seen:
            continue
        seen.add(v)
        vals.append(v)
        if len(vals) >= 3:
            break
    return vals


def _rule_numbers(runs):
    """答案里的带单位数字。多次试跑不完全一致时降置信度并提示不稳定。"""
    out = []
    if not runs:
        return out
    per = [_collect_numbers(r) for r in runs]
    flat = [v for lst in per for v in lst]
    if not flat:
        return out
    if len(per) == 1:
        vals, conf, why = per[0], 0.55, "来自单次试跑答案，建议复核"
    else:
        inter = set(per[0])
        for lst in per[1:]:
            inter &= set(lst)
        if inter:
            vals = sorted(inter)[:3]
            conf = 0.8 if len(per) >= 3 else 0.7
            why = "%d 次试跑答案一致" % len(per)
        else:
            vals = sorted(set(per[0]))[:3]
            conf, why = 0.3, "多次试跑数值不一致，慎用（稳定性检测会再次验证）"
    if vals:
        out.append({"kind": "answer_number", "value": vals, "confidence": conf,
                    "source": "答案中的数量陈述", "why": why, "review": conf < 0.7})
    return out


# ---------------- 规则：表格 ----------------
def _rule_table(runs):
    out = []
    if not runs:
        return out
    hits = 0
    rows_min = None
    for r in runs:
        ans = str(r.get("answer") or "")
        rows = [l for l in ans.splitlines() if l.strip().startswith("|")]
        if len(rows) >= 3:            # 表头 + 分隔 + 至少一行
            hits += 1
            rows_min = len(rows) if rows_min is None else min(rows_min, len(rows))
    if not hits:
        return out
    n = len(runs)
    conf = 0.75 if hits == n else 0.45
    out.append({"kind": "answer_structure", "check": "table",
                "rows": int(rows_min or 3), "confidence": conf,
                "source": "答案中的 markdown 表格",
                "why": ("%d/%d 次试跑输出表格" % (hits, n)) if n > 1 else "答案含表格",
                "review": conf < 0.7})
    return out


# ---------------- 规则：题目里的字数约束 ----------------
def _rule_wordcount(task):
    q = str((task or {}).get("query") or "")
    m = _LEN_MIN.search(q)          # 先判下限，避免「不少于」被上限正则抢走
    if m:
        return [{"kind": "answer_structure", "check": "wordcount",
                 "min": int(m.group(1)), "confidence": 0.9,
                 "source": "题面长度约束", "why": "题面要求「%s」" % m.group(0),
                 "review": False}]
    m = _LEN_MAX.search(q) or _LEN_MAX2.search(q)
    if m:
        return [{"kind": "answer_structure", "check": "wordcount",
                 "max": int(m.group(1)), "confidence": 0.9,
                 "source": "题面长度约束", "why": "题面要求「%s」" % m.group(0),
                 "review": False}]
    return []


# ---------------- 规则：答案实体 ----------------
def _rule_entities(runs, task):
    """答案里出现、题面里没有的路径/标识符/引号文本 —— 复用复述不算证据。"""
    out = []
    if not runs:
        return out
    q = str((task or {}).get("query") or "")
    per = []
    for r in runs:
        ans = str(r.get("answer") or "")
        cand = []
        for m in _PATHISH.finditer(ans):
            cand.append(m.group(0))
        for m in _IDENTISH.finditer(ans):
            cand.append(m.group(0))
        for m in _QUOTED.finditer(ans):
            g = m.group(1) or m.group(2) or ""
            if g:
                cand.append(g)
        keep = []
        for c in cand:
            c = _norm(c)
            if 2 <= len(c) <= 40 and c not in q and c not in keep:
                keep.append(c)
        per.append(keep)
    if not per:
        return out
    counter = {}
    for lst in per:
        for c in set(lst):
            counter[c] = counter.get(c, 0) + 1
    n = len(per)
    picked = sorted(counter.items(), key=lambda kv: (-kv[1], -len(kv[0])))[:3]
    for c, k in picked:
        conf = 0.6 if k == n and n > 1 else 0.4
        out.append({"kind": "answer_contains", "value": c, "confidence": conf,
                    "source": "答案中的独特实体",
                    "why": ("%d/%d 次试跑都出现" % (k, n)) if n > 1 else "答案出现该实体，建议复核",
                    "review": conf < 0.7})
    return out


# ---------------- 对外 ----------------
def draft(task, runs, limit=8):
    """生成判据草稿列表（按置信度降序，同类去重，上限 limit）。"""
    runs = [r for r in (runs or []) if isinstance(r, dict)]
    items = []
    items += _rule_tools(runs)
    items += _rule_files(runs, task)
    items += _rule_numbers(runs)
    items += _rule_table(runs)
    items += _rule_wordcount(task)
    items += _rule_entities(runs, task)

    # 去重：同 kind + 同 value（含结构参数）
    uniq, seen = [], set()
    for it in items:
        key = json.dumps({"k": it.get("kind"),
                          "v": it.get("value"),
                          "c": it.get("check"),
                          "r": it.get("rows")}, ensure_ascii=False, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(it)
    uniq.sort(key=lambda x: (-float(x.get("confidence") or 0),
                             _KIND_ORDER.get(x.get("kind"), 9)))
    return uniq[:limit]


def to_judge(item):
    """把草稿条目转成题目 JSON 里的正式 judge（剔除元字段）。"""
    j = {"kind": item.get("kind")}
    for k in ("value", "check", "rows", "cols", "min", "max", "pattern",
              "levels", "min_each", "prefix", "count", "any", "tolerance",
              "soft", "turn", "code", "expect", "timeout"):
        if k in item and item[k] is not None:
            j[k] = item[k]
    return j


_LIST_KINDS = ("tool_used", "tool_used_any", "answer_contains_all",
               "answer_contains", "answer_not_contains", "answer_not_regex", "answer_number")


def parse_text(item, text):
    """把用户在页面上编辑过的参数文本回写进草稿条目。

    - 列表类（工具名/数字/子串）：逗号或中文逗号分隔；answer_number 转 float
    - answer_structure：文本是 JSON（如 {"check":"wordcount","max":40}），合并进条目
    - 其余：整串作为 value
    text 为空时保留草稿原值（用户没改就照样提交）。
    """
    it = dict(item or {})
    t = "" if text is None else str(text).strip()
    if not t:
        return it
    kind = it.get("kind")
    if kind == "answer_structure":
        obj = json.loads(t)
        if not isinstance(obj, dict):
            raise ValueError("结构判据参数需为 JSON 对象")
        # 换 check 时清掉旧口径的字段，避免 rows 与 wordcount 混存（判分端按 check 取值）
        for k in ("value", "check", "pattern", "levels", "min_each",
                  "rows", "cols", "min", "max", "count", "prefix"):
            it.pop(k, None)
        it.update(obj)
        return it
    if kind in _LIST_KINDS:
        parts = [x.strip() for x in re.split(r"[,，]", t) if x.strip()]
        if kind == "answer_number":
            vals = []
            for p in parts:
                try:
                    vals.append(float(p.replace(",", "")))
                except ValueError:
                    continue
            if not vals:
                raise ValueError("answer_number 需至少一个数字")
            it["value"] = vals
        else:
            if len(parts) > 1:
                it["value"] = parts
            elif parts:
                it["value"] = parts[0]
        return it
    it["value"] = t
    return it


def merge_judges(existing, picked):
    """把勾选的判据并入题目（已有的同 kind+value 不重复添加）。"""
    out = list(existing or [])
    keys = {(j.get("kind"), json.dumps(j.get("value"), ensure_ascii=False, sort_keys=True),
             j.get("check")) for j in out}
    added = 0
    for item in (picked or []):
        j = to_judge(item) if "confidence" in item or "source" in item else dict(item)
        k = (j.get("kind"), json.dumps(j.get("value"), ensure_ascii=False, sort_keys=True),
             j.get("check"))
        if k in keys:
            continue
        keys.add(k)
        out.append(j)
        added += 1
    return out, added
