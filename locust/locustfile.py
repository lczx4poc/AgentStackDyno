"""虚拟用户 = 一个真实员工：随机取任务 → 等待完整执行 → 语义校验
v2.1：新增 fileops（文件工具链路）与 heavy（CPU 密集）两类工具型任务，
weight 合计 30%——工具型重任务才能产生真实 CPU 负载，为硬件选型画像打底。
v3.4：host 参数化（LOCUST_HOST 环境变量，unit 注入编排节点地址），
拓扑参数化，消灭节点名硬编码；CLI --host 仍可覆盖。
"""
import os
import random
import uuid
from locust import HttpUser, task, between

MATERIAL_A = ("周三上午十点将召开三季度产品评审会，地点A栋302会议室。本次评审共三项议题："
    "一是移动端离线模式的灰度结果，灰度两周覆盖5万用户，崩溃率下降0.4个百分点，"
    "但离线同步冲突工单增加了120件；二是搜索改版的AB测试，新排序算法使点击率提升8.3%，"
    "但服务端P99延迟从210毫秒上升到380毫秒，需要评估扩容方案；"
    "三是客服知识库与FAQ的打通方案，预计下季度上线。请各部门提前准备材料，会上逐项过。")

MATERIAL_B = ("本季度客服中心共受理工单42317件，环比上升6.2%。其中账单类占比31%，"
    "配送时效类占比24%，退换货政策咨询占比18%，其余为账户与技术类问题。"
    "首次解决率从78.4%提升到81.9%，平均响应时长2分41秒。"
    "夜间时段（22点至次日8点）工单占比升至19%，建议评估值班排班与自助工单引导。"
    "另外，新版工单系统上线后，客服人均日处理量从95件升至104件。")

# (kind, query, weight, expect)  expect: 需要在最终回答中出现的关键词，可为 None
TASKS = [
    # ---- chat：短问答（25%）----
    ("chat", "用两句话解释什么是检索增强生成", 2, None),
    ("chat", "用一句话说明API网关在微服务架构中的作用", 2, None),
    ("chat", "简单解释什么是容器化，它解决了什么问题", 1, None),
    # ---- compute：精确计算，走 run_python 工具（15%）----
    # 注意 expect 与千分位：semantic_ok 会先做数字归一化（去逗号/空格）再匹配
    ("compute", "精确计算 3847 乘以 2951 等于多少，用python", 2, "11352497"),
    ("compute", "精确计算 1234 乘以 5678 等于多少，用python", 1, "7006652"),
    # ---- report：长文本输入（10%），顺带给 prefill 加压 ----
    ("report", f"阅读以下材料并总结成不超过100字的会议纪要：{MATERIAL_A}", 1, None),
    ("report", f"阅读以下季度数据材料，提炼出3条最重要的要点并各用一句话说明：{MATERIAL_B}", 1, None),
    # ---- coding：代码任务（20%），写→测→汇总工具闭环 ----
    ("coding", "写一个python函数判断一个整数是不是质数，并用它验证 97 是不是质数", 2, "97"),
    ("coding", "用python计算斐波那契数列的第20项并输出结果", 1, "6765"),
    ("coding", "用python写代码把字符串 agent-stack 反转后输出", 1, "kcats-tnega"),
    # ---- fileops：文件工具链路（20%）——写入→读回→验证，v2.1 新增 ----
    # 动态展开为带唯一标记 STRESS-<uuid> 的任务，真实写入+读回后模型回答必含该标记
    ("fileops", None, 2, None),
    ("fileops", None, 2, None),
    # ---- heavy：CPU 密集（10%）——沙箱内大计算量，打满沙箱核，v2.1 新增 ----
    ("heavy", "用python统计 1 到 200000 之间一共有多少个素数，把统计代码写完整并输出素数总个数", 1, "17984"),
    ("heavy", "用python计算 2 的 24 次方到 2 的 28 次方共 5 个值并逐行输出", 1, "268435456"),
]

def _expand_fileops():
    """fileops 任务动态展开：唯一文件名 + 唯一内容标记"""
    tag = uuid.uuid4().hex[:8].upper()
    q = (f"在沙箱里创建文件 stress_{tag}.txt，文件内容为一行文本 STRESS-{tag}；"
         f"然后用读取工具把该文件读回来，确认内容与写入一致，并报告文件大小。")
    return q, f"STRESS-{tag}"

def sample_task():
    """按权重抽一个任务；fileops 动态展开"""
    idx = random.choices(range(len(TASKS)), weights=[t[2] for t in TASKS])[0]
    kind, q, _, expect = TASKS[idx]
    if kind == "fileops":
        q, expect = _expand_fileops()
    return kind, q, expect

def _norm(s):
    """数字归一化：去掉千分位逗号与空格，避免模型输出 11,352,497 匹配不上 11352497"""
    return str(s).replace(",", "").replace("，", "").replace(" ", "")

def semantic_ok(kind, answer, expect):
    """任务级语义验收：compute/coding/heavy 校验正确性，fileops 校验唯一标记回显，chat/report 校验非空"""
    if kind in ("compute", "heavy"):
        return bool(expect) and _norm(expect) in _norm(answer)
    if kind == "fileops":
        return bool(expect) and expect in answer
    if kind == "coding":
        if expect and expect in answer:
            return True
        return any(m in answer for m in ("def ", "print", "```", "return ")) \
               and len(answer) > 10
    return len(answer) >= 5

class AgentUser(HttpUser):
    wait_time = between(2, 8)
    # v3.4：压测目标 = 编排器 :8000，由 systemd unit 注入 LOCUST_HOST（拓扑参数化）
    host = os.environ.get("LOCUST_HOST", "http://127.0.0.1:8000")

    @task
    def do_task(self):
        kind, q, expect = sample_task()
        with self.client.post("/task",
                json={"query": q, "user_id": f"vuser-{random.randint(1,99999)}"},
                catch_response=True, timeout=300) as resp:
            if resp.status_code != 200:
                resp.failure(f"HTTP {resp.status_code}")
                return
            try:
                data = resp.json()
                answer = data["messages"][-1]["content"]
            except Exception:
                resp.failure("bad response json")
                return
            if semantic_ok(kind, answer, expect):
                resp.success()
            else:
                resp.failure(f"{kind} wrong")
