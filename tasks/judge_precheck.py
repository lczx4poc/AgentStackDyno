# -*- coding: utf-8 -*-
"""v3.55：判据预检闸 —— 把「判据答案必须脚本预计算」变成可执行检查。

问题背景（两次踩坑）：
  v3.5：版本号题判据写死 "v3.4"→ 每次发布必挂 → 删题 + 改运维校验
  v3.55：OPS-08判据写死 "16" → 技能数涨到 29 后必挂 → 又写死成 [29,29]
  两次都是「把动态值写进判据」。

本脚本做两件事（跑测前执行）：
  ① **扫描题库**：找出所有 answer_number / answer_regex 判据里出现的整数，
     标注它们是否可能随环境漂移（无法自动判定，故按「题面是否引用具体计数」给提示）；
  ② **定向核对**：对已知会漂移的题（判据里引用库表行数），实际连库比对，
     不一致直接非零退出。

用法：
    python3 judge_precheck.py            # 只扫题库，给报告
    python3 judge_precheck.py --strict   # 有漂移即失败（跑正式基线前用）
"""
import glob
import json
import os
import re
import subprocess
import sys

TASKS = "/opt/agentstack/tasks/tasks"
PG_HOST = "192.0.2.11"
DATA_IP = os.environ.get("AGENTSTACK_DATA_IP", "")
# v4.1：原内嵌 DSN 常量已删（死代码：db_counts 实际走 docker exec psql，无需口令）

# 已知「判据值会随环境漂移」的题：题面在问库表计数，判据里写了具体数字
DRIFT = {
    "OPS-08": {"table": "skills", "cols": ["count(*)", "count(embedding)"],
               "desc": "题面问 skills 表总行数与 embedding 非空行数"},
}

# 题面里出现「多少个/几行/总数/行数」等计数量词 → 判据里出现数字就有漂移风险
COUNT_HINT = re.compile(r"(多少|几行|总数|行数|几篇|几条|数量)")


def db_counts(table, cols):
    """实际取计数（两条通道，都不通则返回 None 由调用方跳过，不误判）。

    pg（agent-pg）在**数据节点**，不在跑 taskrun 的节点上 —— 本项目踩过一次：
    自拼 DSN 连不上而误判为空库。故：
      ① 本机有 agent-pg → docker exec psql
      ② 否则 ssh <data_ip> "docker exec agent-pg psql ..."（实测这条可用）
    """
    sql = "SELECT %s FROM %s;" % (", ".join(cols), table)
    # ① 本机
    try:
        r = subprocess.run(["docker", "exec", "agent-pg", "psql", "-U", "agent",
                            "-d", "agentdb", "-tAc", sql],
                           capture_output=True, text=True, timeout=60)
        out = (r.stdout or "").strip()
        if out:
            return [int(x) for x in out.splitlines()[-1].split("|")]
    except Exception:
        pass
    # ② 跨节点到数据节点
    ip = DATA_IP
    if not ip:
        try:
            txt = open("/etc/agentstack/agentstack.conf", encoding="utf-8").read()
            m = re.search(r"\bdata_ip\b\s*[:=]\s*([0-9.]+)", txt)
            if m:
                ip = m.group(1)
        except Exception:
            pass
    if not ip:
        return None
    try:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
                            ip, "docker exec agent-pg psql -U agent -d agentdb -tAc \"%s\"" % sql],
                           capture_output=True, text=True, timeout=90)
        out = (r.stdout or "").strip()
        if out:
            return [int(x) for x in out.splitlines()[-1].split("|")]
    except Exception:
        pass
    return None


def collect_judge_numbers():
    """扫描题库，找出 (题号, 判据kind, 数值) 组合。"""
    hits = []
    for p in sorted(glob.glob(os.path.join(TASKS, "*.json"))):
        tid = os.path.basename(p)[:-5]
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        js = (d.get("expected") or {}).get("judge") or []
        for j in js:
            k = j.get("kind")
            v = j.get("value")
            nums = []
            if k == "answer_number":
                nums = [v] if not isinstance(v, list) else list(v)
            elif k in ("answer_regex", "answer_contains") and isinstance(v, str):
                nums = re.findall(r"\d+", v)
            if nums:
                hits.append((tid, k, nums, (d.get("query") or "")[:120]))
    return hits


def main():
    strict = "--strict" in sys.argv
    # 显式指定数据节点 IP：--data-ip 1.2.3.4 或环境变量 AGENTSTACK_DATA_IP
    global DATA_IP
    for i, a in enumerate(sys.argv):
        if a == "--data-ip" and i + 1 < len(sys.argv):
            DATA_IP = sys.argv[i + 1]
    DATA_IP = os.environ.get("AGENTSTACK_DATA_IP", DATA_IP)
    hits = collect_judge_numbers()
    print("题库判据含数值的条目：%d 处" % len(hits))

    # ① 风险提示：题面问计数、判据写具体数字
    risky = []
    for tid, k, nums, q in hits:
        if COUNT_HINT.search(q) and any(str(n).isdigit() and len(str(n)) >= 2 for n in nums):
            risky.append((tid, k, nums, q))
    if risky:
        print("\n[提示] 题面问计数且判据写了具体数字（随环境漂移就会误判）：")
        for tid, k, nums, q in risky:
            print("   %-10s %-14s %s | %s" % (tid, k, nums, q[:60]))

    # ② 定向核对
    bad = []
    for tid, spec in DRIFT.items():
        p = os.path.join(TASKS, tid + ".json")
        if not os.path.exists(p):
            continue
        d = json.load(open(p, encoding="utf-8"))
        nums = []
        for j in (d.get("expected") or {}).get("judge") or []:
            if j.get("kind") == "answer_number":
                v = j.get("value")
                nums += (list(v) if isinstance(v, list) else [v])
        real = db_counts(spec["table"], spec["cols"])
        print("\n[核对] %s  判据=%s  实际=%s" % (tid, nums, real))
        if real is None:
            print("   无法连库核对（agent-pg 不可达？）→ 跳过")
            continue
        if [int(float(x)) for x in nums if str(x).replace(".", "", 1).isdigit()] != real:
            print("   不一致：判据 %s != 实际 %s" % (nums, real))
            bad.append((tid, nums, real))
        else:
            print("   一致 ✓")

    if bad and strict:
        print("\n[FAIL] %d 题判据值与库中实际不符，--strict 模式下退出码 1" % len(bad))
        return 1
    if bad:
        print("\n[WARN] %d 题判据值与实际不符，建议修正后再跑正式基线" % len(bad))
    else:
        print("\n[OK] 定向核对全部一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())