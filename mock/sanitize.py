#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mock.sanitize —— fixture 脱敏流水线（4.2a / v4.2 / v4.35）

roadmap 4.2 要求：密钥、内网 IP、邮箱、手机号、主机名规则替换；
脱敏报告随 fixture 一起保存，供人工抽检。

设计约束：
- 确定性占位：同一原文 → 同一占位（<IP_1> 始终指同一个 IP），保留可分析性；
- 只动"内容字符串"，不动结构键名（回放协议不受影响）；
- 报告含规则名、命中次数、样例原文（样例本身已按规则二次掩码，不泄值）；
- 幂等：已是占位形态（<PW> / <IP_1> / ${VAR} / ***）不再二次替换。

口令规则的分层（v4.35 重写，修 v4.2 的字符集缺陷）
-------------------------------------------------------
v4.2 用的是 `[0-9a-zA-Z./+=_-]{8,}`：字符集不含 `@ ! # $ % ^ & *`。
运维口令普遍带符号，`密码 P@ss!2026` 这种值会在 `@` 处截断、剩余长度不足 8 位，
整条规则不命中，且报告里不留任何痕迹。现在改为"以右边界定值"而不是
"以字符集定值"，分三层：

  A_EQ    赋值形态   PASSWORD=xxx / "password"=xxx
          —— 分隔符是等号，语义明确，值 ≥4 位即掩
  A_COLON 冒号形态   密码：xxx / 密码是 xxx / password: xxx / "password": "xxx"
          —— 语句形态，值与英文散文易混；带引号时值 ≥4 位即掩，
             不带引号时要求"像口令"且 ≥6 位
  B_BARE  裸空格形态 密码 xxx / password xxx
          —— 同上，不带引号时要求"像口令"且 ≥6 位

"像口令"的判据是含至少一个数字或强符号（`! @ # $ % ^ & * + = ? ~ |`），
`.` `/` `-` `_` 这类标点不算 —— 否则 `password policy.`、`/opt/app/.env`
都会被当成口令。这样 `password authentication failed` 与路径不会被误掩，
而 `密码 P@ss!2026`、`密码 0d49d658…` 都命中。

值不含空白 / 引号 / 中英文标点 / 括号 / 尖括号 / 反斜杠 / 中日韩字符。
尖括号被排除，`<PW>` 因而天然幂等；中日韩字符被排除，中文散文不会被吞。
"""
from __future__ import annotations

import re

# 值：不含空白 / 引号 / 中英文标点 / 括号 / 尖括号 / 反斜杠 / 中日韩字符
# （中日韩字符排除后，中文散文不会被当成口令值吞掉）
# （`*` 与 `=` 也排除：出现在口令值里几乎都是正则/表达式，宁可整条不命中也不半掩）
_VAL = r"""([^\s"'`，。；、,;:：)\]}>】」』({[\\*=\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]{1,80})"""

_KEYWORD = r"(?:密码|口令|passwd|password|pwd)"

# 闭合引号回引：带引号的值必须成对，避免替换后多出一个引号
BACKQ2 = '\\2'

# 已是占位形态（固定占位 / 变量插值 / 掩码星号 / xxx）
_PLACEHOLDER = re.compile(
    r"^(?:<[A-Za-z][A-Za-z0-9_]*(?:_\d+)?>|\$\{[^}]*\}|@[A-Za-z][A-Za-z0-9_]*@|\*{2,}|x{4,}|X{4,}|•+)$")


def _is_placeholder(s):
    return bool(_PLACEHOLDER.match(s))


def _credentialish(s):
    """值是否"像口令"：含数字或符号。纯英文单词（authentication/policy）不像。"""
    return bool(re.search(r"[0-9!@#$%^&*+=?~|]", s))


def _pw_sentence(m):
    """A_COLON / B_BARE：语句形态。带引号阈值 3，不带引号要求"像口令"且 ≥6。"""
    head, quote, val = m.group(1), m.group(2), m.group(3)
    if _is_placeholder(val):
        return m.group(0)
    if quote:
        if len(val) < 3:
            return m.group(0)
    elif len(val) < 6 or not _credentialish(val):
        return m.group(0)
    return head + quote + "<PW>" + quote


def _pw_assign(m):
    """A_EQ：赋值形态，值 ≥4 即掩。"""
    head, quote, val = m.group(1), m.group(2), m.group(3)
    if _is_placeholder(val) or len(val) < 4 or val[:1] == "$":
        return m.group(0)
    # 代码表达式（cfg.get / os.environ）几乎必带点号；口令极少带点号
    if "." in val and not _credentialish(val):
        return m.group(0)
    return head + quote + "<PW>" + quote


def _dsn(m):
    return m.group(1) + "<PW>" + m.group(3)


def _sshpass(m):
    return m.group(1) + "<PW>"


_RULES = [
    ("key", re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), lambda m: "<KEY>"),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]{12,}"), lambda m: "Bearer <KEY>"),
    # DSN：://user:pw@host —— 取 authority 内最后一个 @，容忍口令里出现 @ 与 :
    ("dsn_pw", re.compile(
        r"(://[^:/@\s]+:)([^/\s]{1,}?)(@)(?=[^@/\s]*[/?#]|[^@/\s]*$)"), _dsn),
    # A_EQ
    ("password", re.compile(
        r"(?i)(" + _KEYWORD + r"""["']?\s*=\s*)(["']?)""" + _VAL + r"""(?![*=])""" + BACKQ2), _pw_assign),
    # A_COLON
    ("password", re.compile(
        r"(?i)(" + _KEYWORD + r"""["']?\s*(?:是|为)?\s*[:：]\s*)(["']?)""" + _VAL + r"""(?![*=])""" + BACKQ2), _pw_sentence),
    # B_BARE
    ("password", re.compile(
        r"(?i)(" + _KEYWORD + r"""\s*(?:是|为)?\s+)(["']?)""" + _VAL + r"""(?![*=])""" + BACKQ2), _pw_sentence),
    # 命令行：sshpass -p xxx / -p'xxx' / -p "xxx" / --password=xxx
    ("sshpass", re.compile(
        r"""(?i)(sshpass\s+(?:-p|--password)[\s=]+)(?:'[^']{2,}'|"[^"]{2,}"|""" + _VAL + r")"""), _sshpass),
    ("int_ip", re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"), None),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), None),
    ("cn_mobile", re.compile(r"\b1[3-9]\d{9}\b"), None),
    ("hostname", re.compile(r"\bagent-[a-z]\d?\b"), None),
    # ---- 元信息：内部模型名 / 构建号 / 实验日期 ----
    # 这三类不是凭据，但会暴露内部用的是什么模型、迭代到第几版、哪几轮实验。
    # 只用于 fixtures 与对外文档的检查与清洗，勿在业务代码路径上调用。
    ("model_id", re.compile(
        r"\bqwen\d+(?:\.\d+)*(?:-[a-z0-9][a-z0-9._-]*)?\b", re.I), None),
    # 构建号必须带 -D 段，避免误伤 4.35 这类普通版本号
    ("internal_build", re.compile(
        r"\bv\d+\.\d+(?:\.\d+)?-D\d+[a-z]?\b", re.I), None),
    # 内部实验日期用 8 位紧凑写法（20261119）；2026-11-19 这类正常日期不在此列
    ("internal_date", re.compile(r"\b202\d(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\b"), None),
]


class _Mapper:
    """确定性映射：同值同占位。hits 记录逐规则出现次数（含固定占位类规则）。"""

    def __init__(self):
        self.map = {}
        self.hits = {}

    def ph(self, kind, val):
        if val not in self.map:
            self.map[val] = "<%s_%d>" % (kind.upper(), len(self.map) + 1)
        return self.map[val]

    def hit(self, name):
        self.hits[name] = self.hits.get(name, 0) + 1


def sanitize_text(s, mapper):
    hits = []
    out = s
    for name, pat, repl in _RULES:
        def _sub(m, _name=name, _repl=repl):
            orig = m.group(0)
            new = _repl(m) if _repl is not None else mapper.ph(_name, orig)
            if new == orig:
                return orig
            hits.append(_name)
            mapper.hit(_name)
            return new
        out = pat.sub(_sub, out)
    return out


def new_mapper():
    return _Mapper()


def sanitize_obj(obj, mapper=None):
    """递归处理 dict/list/str。返回 (新对象, 命中总数)。"""
    if mapper is None:
        mapper = _Mapper()
    n = 0

    def _walk(o):
        nonlocal n
        if isinstance(o, str):
            new = sanitize_text(o, mapper)
            if new != o:
                n += 1
            return new
        if isinstance(o, dict):
            return {k: _walk(v) for k, v in o.items()}
        if isinstance(o, list):
            return [_walk(v) for v in o]
        return o

    return _walk(obj), n


def sanitize_report(mapper):
    """人工抽检报告：逐规则出现次数 + 确定性占位的去重值列表（不回显原值）。"""
    from collections import Counter
    c = Counter()
    for val in mapper.map.keys():
        for name, pat, _ in _RULES:
            if pat.search(val):
                c[name] += 1
                break
    return {"distinct": len(mapper.map),
            "by_rule": dict(c),
            "hits": dict(mapper.hits),
            "total_hits": sum(mapper.hits.values()),
            "placeholders": sorted(mapper.map.values())}


def check_text(s):
    """试跑：本条文本会被哪些规则命中（不改动原文）。"""
    m = _Mapper()
    sanitize_text(s, m)
    return m.hits


def _main(argv):
    """CLI：python3 -m mock.sanitize --check <file|dir>...   只报告，不写盘。

    退出码：报文里仍有 password / dsn_pw / sshpass 命中 → 1；否则 0。
    """
    import argparse
    import json
    import os
    from collections import Counter

    ap = argparse.ArgumentParser(description="fixture 口令残留检查（只读）")
    ap.add_argument("--check", nargs="+", required=True, help="文件或目录")
    ap.add_argument("--limit", type=int, default=20, help="每文件最多展示多少条命中行")
    ap.add_argument("--quiet", action="store_true", help="只打汇总")
    a = ap.parse_args(argv)

    targets = []
    for t in a.check:
        if os.path.isdir(t):
            for base, _, fs in os.walk(t):
                if "__pycache__" in base:
                    continue
                for f in sorted(fs):
                    if f.endswith((".jsonl", ".json", ".txt", ".md", ".yaml", ".yml", ".conf", ".env")):
                        targets.append(os.path.join(base, f))
        else:
            targets.append(t)

    grand = Counter()
    for p in targets:
        per = Counter()
        shown = 0
        with open(p, encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f, 1):
                h = check_text(line)
                if not h:
                    continue
                per.update(h)
                if shown < a.limit and not a.quiet:
                    shown += 1
                    print("  %s:%d  %s" % (os.path.basename(p), i, ",".join(sorted(h))))
        if per:
            print("%-60s %s" % (os.path.relpath(p), dict(per)))
            grand.update(per)
    print("\n合计: %s" % (dict(grand) or "无命中"))
    print(json.dumps({"hits": dict(grand)}, ensure_ascii=False))
    return 1 if (grand.get("password") or grand.get("dsn_pw") or grand.get("sshpass")) else 0


if __name__ == "__main__":
    import sys
    raise SystemExit(_main(sys.argv[1:]))
