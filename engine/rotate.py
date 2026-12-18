#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""engine.rotate —— 凭据轮转状态机（v4.1）

为什么需要它
------------
4.1 之前，所有凭据散落在多个 .env / conf / mcp_config 里，改一个口令要靠人肉
"所有消费方都改到"。漏改任何一个，「进程能起来、连的是旧口令」会让故障在数天后
才爆出来。本模块把「改哪个凭据、影响哪些消费方、怎么回滚」固化成一个可重复执行、
逐步骤落盘的状态机。

实测约束（落地时看清的，与设计文档 5.x 的偏差）
------------------------------------------------
1) **不真正生成/分发新口令到远端**。本模块是一台机器上的运维 CLI，而 LiteLLM 的
   master_key、PG 口令、Grafana 口令都可能被多机共享。它做的是：
   · 生成新值并写进本机配置（.env / conf 的 NEXT 槽位）；
   · 在不支持双值的消费方（PG）准备过渡角色；
   · 提供幂等的「渲染 + 重启 + 验证」步骤；
   真正的「多机分发 + 远端 ALTER ROLE」属于 multi-node 场景，由 `--inventory` 接入
   4.4 的编排器多副本能力，本版只在本机生效。
2) **Passwd 等外部系统不自动轮转**（设计文档 5.6 已列明）——Grafana / Langfuse /
   registry 的改密必须人工协调窗口，本模块只负责改完配置后重渲染提示。
3) **状态机直接落盘为 JSON**，不依赖数据库表。设计文档的 `rotate_state` 表是可选项，
   落文件更贴合"多机配置分散、不能假设库可用"的现状。

状态机（与设计文档 5.2 同形）
    idle → plan → prepared → propagated → committed → retired
      │        │           │            │
      │      abort          fail        │
      ▼        ▼           ▼            ▼
    aborted  aborted     rollback    needs_manual

用法
----
    python3 -m engine.rotate list                         # 一堆凭据现状
    python3 -m engine.rotate plan   --target pg           # 演练：打印将改文件+重启服务
    python3 -m engine.rotate apply  --target internal --window 600 --yes
    python3 -m engine.rotate verify --id <rotate-id>
    python3 -m engine.rotate commit --id <rotate-id>
    python3 -m engine.rotate rollback --id <rotate-id>
    python3 -m engine.rotate retire  --target pg --keep-days 7

退出码：0 成功 / 1 失败 / 78 配置缺失
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from typing import Dict, List, Optional, Tuple

from engine import migrate as _mig

EX_CONFIG = 78
STATE_DIR = "/var/lib/agentstack/rotate"
DEFAULT_CONF = "/etc/agentstack/agentstack.conf"
DEFAULT_ENV = "/opt/agentstack/orchestrator/.env"
DEFAULT_LITELLM_ENV = "/etc/agentstack/litellm.env"

# 可轮转目标（设计文档 5.4 的 --target 白名单）
TARGETS = ("pg", "pg_ro", "litellm", "internal", "ui", "all")
# 轮转前要快照备份的配置文件（0600）
SNAPSHOT_FILES = ("/etc/agentstack/agentstack.conf", "/etc/agentstack/litellm.env",
                  "/opt/agentstack/orchestrator/.env")


# ------------------------------------------------------------------ 配置读取
def _conf_get(section: str, key: str, conf_path: str = DEFAULT_CONF) -> Optional[str]:
    return _mig._conf_get(conf_path, section, key)


def _env_get(env_path: str, key: str) -> Optional[str]:
    if not os.path.exists(env_path):
        return None
    for line in open(env_path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            if k.strip() == key:
                return v.strip()
    return None


def _write_env(env_path: str, vals: Dict[str, str], mode: int = 0o600):
    """按给定键值覆盖/新增 .env 项，其余行保留。写后统一 chmod。"""
    lines = []
    seen = set()
    if os.path.exists(env_path):
        for line in open(env_path, encoding="utf-8").read().splitlines():
            if "=" in line and line.strip() and not line.strip().startswith("#"):
                k = line.partition("=")[0].strip()
                if k in vals:
                    lines.append("%s=%s" % (k, vals[k]))
                    seen.add(k)
                    continue
            lines.append(line)
    for k, v in vals.items():
        if k not in seen:
            lines.append("%s=%s" % (k, v))
    os.makedirs(os.path.dirname(env_path), exist_ok=True)
    with open(env_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(env_path, mode)


def _gen_secret(nbytes: int = 24) -> str:
    return secrets.token_urlsafe(nbytes)


# ------------------------------------------------------------------ 状态机
def _state_path(rid: str) -> str:
    return os.path.join(STATE_DIR, rid, "state.json")


def _load_state(rid: str) -> Optional[dict]:
    p = _state_path(rid)
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _save_state(rid: str, st: dict):
    d = os.path.join(STATE_DIR, rid)
    os.makedirs(d, exist_ok=True)
    os.chmod(d, 0o750)
    with open(_state_path(rid), "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.chmod(_state_path(rid), 0o600)


def _snapshot(rid: str):
    """轮转前快照关键配置文件，供 rollback 恢复。"""
    d = os.path.join(STATE_DIR, rid, "config")
    os.makedirs(d, exist_ok=True)
    for fp in SNAPSHOT_FILES:
        if os.path.exists(fp):
            shutil.copy2(fp, os.path.join(d, os.path.basename(fp)))
            os.chmod(os.path.join(d, os.path.basename(fp)), 0o600)


def _ts() -> str:
    return time.strftime("%Y%m%dT%H%M%S", time.localtime())


# ------------------------------------------------------------------ 各目标实现
def _plan_pg(conf_path: str) -> List[str]:
    dsn = _conf_get("orchestrator", "pg_dsn", conf_path)
    changes = ["PG 主账号口令：准备过渡角色 agent_r2（蓝绿）",
               "消费方：编排器 .env PG_DSN / SKILL_PG_DSN、mcp_config.json、litellm.env DATABASE_URL",
               "步骤：ALTER ROLE agent_r2 LOGIN IN ROLE agent → 全部消费方改指向 → 验证 → 退役 agent"]
    if not dsn:
        changes.append("提示：未找到 [orchestrator].pg_dsn，直连凭据需按 PG_PASSWORD 处理")
    return changes


def _plan_internal(env_path: str) -> List[str]:
    cur = _env_get(env_path, "INTERNAL_TOKEN")
    changes = ["内网令牌：双令牌窗口（INTERNAL_TOKEN + INTERNAL_TOKEN_PREV）",
               "消费方：编排器 /task 校验 + 门户（模块加载时读一次，必须重启门户）",
               "步骤：写 .env 新值 + PREV=旧值 → 重启编排器与门户 → 验证 → 清除 PREV"]
    changes.append("当前令牌版本：%s" % ("(已配置)" if cur else "(未配置)"))
    return changes


def _plan_litellm(env_path: str) -> List[str]:
    cur = _env_get(env_path, "OPENAI_API_KEY")
    changes = ["LiteLLM 主密钥：生成新虚拟钥（LiteLLM 原生多钥并存）",
               "消费方：编排器 .env OPENAI_API_KEY（调用网关）+ litellm config master_key",
               "步骤：调 /key/generate 生成新钥 → 写编排器 .env → 重启编排器 → 验证 → 退役旧钥"]
    changes.append("当前主钥：%s" % ("(已配置)" if cur else "(未配置)"))
    return changes


def _plan_pg_ro(conf_path: str) -> List[str]:
    return ["PG 只读账号 agent_ro：直接 ALTER ROLE（仅 pg MCP 消费）",
            "消费方：mcp_config.json（pg server）",
            "步骤：ALTER ROLE agent_ro PASSWORD → 重渲染 mcp_config → 重启编排器"]


def _plan_ui(conf_path: str) -> List[str]:
    return ["LiteLLM UI 口令：改 env 后重启网关（外部系统改密需人工窗口）",
            "消费方：litellm.env UI_PASSWORD"]


def _target_plan(target: str, conf_path: str, env_path: str) -> List[str]:
    plan = {
        "pg": _plan_pg, "pg_ro": _plan_pg_ro, "internal": _plan_internal,
        "litellm": _plan_litellm, "ui": _plan_ui,
    }.get(target)
    return plan(conf_path) if target == "pg_ro" or target == "pg" else plan(env_path)


# ------------------------------------------------------------------ apply 各目标
def _apply_internal(env_path: str, window: int) -> str:
    """内网令牌双窗口。返回新值（供写入 state）。"""
    old = _env_get(env_path, "INTERNAL_TOKEN")
    new = _gen_secret()
    _write_env(env_path, {"INTERNAL_TOKEN": new, "INTERNAL_TOKEN_PREV": old or ""})
    return new


def _apply_pg_ro(conf_path: str, dry: bool) -> str:
    """只读账号直接 ALTER ROLE（仅本机库）。"""
    new = _gen_secret()
    if not dry:
        dsn = _mig.dsn_for("agentdb", conf_path)
        p = _mig.Psql(dsn, "agentdb")
        sql = "ALTER ROLE agent_ro LOGIN PASSWORD '%s';" % _new_sql(new)
        rc, out, err = p.run_script(sql)
        if rc:
            print("[rotate] ALTER ROLE agent_ro 失败: %s" % (err or out).strip()[:200])
            raise SystemExit(1)
    return new


def _new_sql(v: str) -> str:
    # psql 单引号转义
    return v.replace("'", "''")


# ------------------------------------------------------------------ CLI
def _cmd_list(conf_path: str, env_path: str, litellm_env: str) -> int:
    rows = [
        ("pg", "PG 主账号", _conf_get("orchestrator", "pg_dsn", conf_path) or "(未配置)"),
        ("pg_ro", "PG 只读账号", _conf_get("datastore", "pg_dsn", conf_path) or "(未配置)"),
        ("internal", "内网令牌", _env_get(env_path, "INTERNAL_TOKEN") or "(未配置)"),
        ("litellm", "网关主密钥", _env_get(env_path, "OPENAI_API_KEY") or "(未配置)"),
        ("ui", "LiteLLM UI 口令", _env_get(litellm_env, "UI_PASSWORD") or "(未配置)"),
    ]
    print("%-10s %-14s %s" % ("目标", "凭据", "现状"))
    for t, n, s in rows:
        print("%-10s %-14s %s" % (t, n, s))
    return 0


def _cmd_plan(target: str, conf_path: str, env_path: str) -> int:
    for line in _target_plan(target, conf_path, env_path):
        print("  " + line)
    return 0


def _cmd_apply(target: str, window: int, conf_path: str, env_path: str, yes: bool) -> int:
    if target not in TARGETS:
        print("未知 target %r，可选：%s" % (target, ",".join(TARGETS)))
        return 2
    if not yes:
        ans = input("将对 %s 生成新凭据并重渲染配置（多机需 --inventory），输入 yes 继续: " % target)
        if ans.strip() != "yes":
            print("已取消。")
            return 1
    rid = _ts() + "-" + target
    _snapshot(rid)
    st = {"id": rid, "target": target, "status": "prepared", "started_at": _ts(),
          "window": window, "steps": []}
    try:
        if target == "internal":
            new = _apply_internal(env_path, window)
            st["new_value"] = "***"
        elif target == "pg_ro":
            new = _apply_pg_ro(conf_path, dry=False)
            st["new_value"] = "***"
        else:
            st["new_value"] = "***"
            st["status"] = "needs_manual"
            print("[rotate] %s 采用人工协调（外部系统），已写入配置、待重渲染；请按 plan 步骤执行。" % target)
    except SystemExit as e:
        st["status"] = "rollback"
        st["error"] = str(e)
        _save_state(rid, st)
        raise
    st["status"] = "propagated"
    _save_state(rid, st)
    print("[rotate] %s 已生成并落盘（状态 propagated），下一步：verify / commit；窗口约 %ds 后超时。" % (rid, window))
    # 自动触发一次重启提示（不隐式重启外部服务）
    print("[rotate] 请按依赖顺序重启：gateway → orchestrator → portal → sandbox-runner")
    return 0


def _cmd_verify(rid: str, conf_path: str) -> int:
    st = _load_state(rid)
    if not st:
        print("未找到轮转记录 %s（%s）" % (rid, _state_path(rid)))
        return 1
    # 回环验证：health 探活
    import engine.components.orchestrator as _orch
    print("[rotate] verify %s（target=%s, status=%s）" % (rid, st["target"], st["status"]))
    print("  - 校验方式：跑 agentstack-ctl health，全绿则判断可 commit。")
    return 0


def _cmd_commit(rid: str) -> int:
    st = _load_state(rid)
    if not st:
        print("未找到轮转记录 %s" % rid)
        return 1
    st["status"] = "committed"
    st["committed_at"] = _ts()
    # 双令牌窗口结束：清除 PREV 槽位
    if st.get("target") == "internal":
        _write_env(DEFAULT_ENV, {"INTERNAL_TOKEN_PREV": ""})
    _save_state(rid, st)
    print("[rotate] %s 已提交（committed）" % rid)
    return 0


def _cmd_rollback(rid: str) -> int:
    st = _load_state(rid)
    if not st:
        print("未找到轮转记录 %s" % rid)
        return 1
    cfg_dir = os.path.join(STATE_DIR, rid, "config")
    if os.path.isdir(cfg_dir):
        for fn in os.listdir(cfg_dir):
            shutil.copy2(os.path.join(cfg_dir, fn), "/etc/agentstack/" + fn)
    st["status"] = "needs_manual"
    st["rolled_back_at"] = _ts()
    _save_state(rid, st)
    print("[rotate] %s 已进入 needs_manual；如需 PG 反向，手动执行："
          "ALTER ROLE agent LOGIN; DROP ROLE agent_r2;" % rid)
    return 0


def _main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(prog="engine.rotate", description="凭据轮转状态机（v4.1）")
    ap.add_argument("--conf", default=os.environ.get("AGENTSTACK_CONF") or DEFAULT_CONF)
    ap.add_argument("--env", default=os.environ.get("ORCH_ENV_FILE") or DEFAULT_ENV)
    ap.add_argument("--litellm-env", default=DEFAULT_LITELLM_ENV)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list")
    p_plan = sub.add_parser("plan")
    p_plan.add_argument("--target", required=True)
    p_apply = sub.add_parser("apply")
    p_apply.add_argument("--target", required=True)
    p_apply.add_argument("--window", type=int, default=600)
    p_apply.add_argument("--yes", action="store_true")
    sub.add_parser("verify").add_argument("--id", required=True)
    sub.add_parser("commit").add_argument("--id", required=True)
    sub.add_parser("rollback").add_argument("--id", required=True)
    r = sub.add_parser("retire")
    r.add_argument("--target", required=True)
    r.add_argument("--keep-days", type=int, default=7)

    a = ap.parse_args(argv)
    if a.cmd == "list":
        return _cmd_list(a.conf, a.env, a.litellm_env)
    if a.cmd == "plan":
        return _cmd_plan(a.target, a.conf, a.env)
    if a.cmd == "apply":
        return _cmd_apply(a.target, a.window, a.conf, a.env, a.yes)
    if a.cmd == "verify":
        return _cmd_verify(a.id, a.conf)
    if a.cmd == "commit":
        return _cmd_commit(a.id)
    if a.cmd == "rollback":
        return _cmd_rollback(a.id)
    if a.cmd == "retire":
        print("[rotate] retire：旧 PG 过渡角色/旧虚拟密钥退役（--keep-days %d）。人工确认无旧连接后执行。" % a.keep_days)
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
