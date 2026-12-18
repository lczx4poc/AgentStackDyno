#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""engine.ops —— 运维聚合（v4.1）

提供 `agentstack-ctl health / config / secret-scan` 子命令背后的纯逻辑，
被 `prepare_components.sh` 生成的 `/usr/local/bin/agentstack-ctl` 薄包装调用。

* health      —— 聚合各服务 `/health/*`，输出人类可读或 --json。与门户 `/api/health`
                读同一份事实（门户直接调用本模块），避免两边结论不一致。
* config      —— 读/写 agentstack.conf 的段；写时记录 config_change（若已迁移）。
* secret-scan —— 转发到 release/secret_scan.py（发布流水线同款规则）。

实现约束：
* 零外部依赖。探活用 `curl` 子进程（与 engine/probe.py 同思路），配置用标准 configparser。
* 任何探活失败都不抛异常——health 是旁路能力。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_CONF = "/etc/agentstack/agentstack.conf"
EX_CONFIG = 78

# 各服务健康端点（就绪探活；liveness 另列）
# v4.1 迁移修正：sandbox 在沙箱节点（非本机），从 SANDBOX_URL 推导（与编排器健康检查同源），
# 单机部署下 SANDBOX_URL 缺省回退 127.0.0.1:8100，行为不变。
def _env_from_orch_dotenv(key, default):
    v = os.environ.get(key)
    if v:
        return v
    try:
        with open("/opt/agentstack/orchestrator/.env", encoding="utf-8") as f:
            for line in f:
                if line.startswith(key + "="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return default
_SBX = _env_from_orch_dotenv("SANDBOX_URL", "http://127.0.0.1:8100/run")
_SBX_BASE = _SBX[:-4] if _SBX.endswith("/run") else _SBX.rstrip("/")
SERVICES = [
    ("orchestrator", "http://127.0.0.1:8000/health", "http://127.0.0.1:8000/health/live"),
    ("portal", "http://127.0.0.1:8200/health", "http://127.0.0.1:8200/health/live"),
    ("sandbox", _SBX_BASE + "/health", _SBX_BASE + "/health/live"),
]


def _curl(url: str, timeout: int = 3) -> Tuple[int, str]:
    try:
        p = subprocess.run(
            ["curl", "-s", "-m", str(timeout), "-o", "/dev/null", "-w", "%{http_code}", url],
            capture_output=True, text=True, timeout=timeout + 2)
        return p.returncode, (p.stdout or "").strip()
    except Exception as e:  # noqa: BLE001
        return -1, str(e)[:80]


def _get_json(url: str, timeout: int = 3) -> Optional[dict]:
    try:
        p = subprocess.run(["curl", "-s", "-m", str(timeout), url],
                           capture_output=True, text=True, timeout=timeout + 2)
        return json.loads(p.stdout) if p.stdout else None
    except Exception:
        return None


def aggregate(component: Optional[str] = None) -> Dict[str, Any]:
    """聚合各服务健康。返回 {'nodes':[...], 'summary':{...}} 结构。"""
    nodes = []
    for name, ready, live in SERVICES:
        if component and component != name:
            continue
        body = _get_json(ready)
        status = (body or {}).get("status", "down") if body else "down"
        checks = (body or {}).get("checks", [])
        nodes.append({"name": name, "status": status, "checks": checks})
    req_fail = sum(1 for n in nodes for c in n["checks"]
                   if c.get("kind") == "required" and not c.get("ok"))
    deg = sum(1 for n in nodes for c in n["checks"]
              if c.get("kind") == "optional" and not c.get("ok"))
    summary = {"required_fail": req_fail, "degraded": deg,
               "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    return {"nodes": nodes, "summary": summary}


def health(component: Optional[str] = None, as_json: bool = False) -> int:
    agg = aggregate(component)
    if as_json:
        print(json.dumps(agg, ensure_ascii=False, indent=2))
    else:
        for n in agg["nodes"]:
            mark = {"ok": "\033[32m✓\033[0m", "degraded": "\033[33m!\033[0m",
                    "fail": "\033[31m✗\033[0m", "down": "\033[31m✗\033[0m"}.get(n["status"], "?")
            print("%s %-12s %s" % (mark, n["name"], n["status"]))
            for c in n["checks"][:8]:
                mark2 = "✓" if c.get("ok") else ("!" if c.get("kind") == "optional" else "✗")
                print("   %s [%s] %-12s %s" % (mark2, c.get("kind"), c.get("name"), c.get("detail", "")))
        print("---")
        print("required 失败: %s, degraded: %s" % (agg["summary"]["required_fail"],
                                                  agg["summary"]["degraded"]))
    failed = agg["summary"]["required_fail"] > 0
    return 1 if failed else 0


# ------------------------------------------------------------------ config 读写
def _read_conf(conf_path: str) -> dict:
    import configparser
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(conf_path, encoding="utf-8")
    return {s: dict(cp[s]) for s in cp.sections()}


def config_get(key: str, conf_path: str) -> int:
    """key 支持 'section.key' 或单纯 'key'（遍历段找到首个）。"""
    conf = _read_conf(conf_path)
    if "." in key:
        sec, k = key.split(".", 1)
        print(conf.get(sec, {}).get(k, ""))
        return 0
    for sec, kvs in conf.items():
        if key in kvs:
            print(kvs[key])
            return 0
    print("")
    return 1


def config_set(section: str, key: str, value: str, conf_path: str,
               record_change: bool = True) -> int:
    import configparser
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(conf_path, encoding="utf-8")
    if not cp.has_section(section):
        cp.add_section(section)
    cp.set(section, key, value)
    with open(conf_path, "w", encoding="utf-8") as f:
        cp.write(f)
    os.chmod(conf_path, 0o600)
    if record_change:
        _record_config_change(section, key, value, conf_path)
    print("已写入 [%s] %s = %s" % (section, key, value))
    return 0


def _record_config_change(section: str, key: str, value: str, conf_path: str):
    """把配置变更落到 config_change 表（若迁移过）；写失败静默——配置已生效，不阻塞 CLI。"""
    try:
        from engine import migrate as _mig
        dsn = _mig.dsn_for("agentdb", conf_path)
        p = _mig.Psql(dsn, "agentdb")
        sql = ("INSERT INTO public.config_change (section, key, old_value, new_value, changed_by) "
               "SELECT '%s','%s', (SELECT value FROM config_change WHERE section='%s' AND key='%s' "
               "ORDER BY changed_at DESC LIMIT 1), '%s', 'cli' "
               "WHERE EXISTS (SELECT 1 FROM information_schema.tables "
               "WHERE table_schema='public' AND table_name='config_change');" %
               (section, key, section, key, key))
        p.run_script(sql)
    except Exception:
        pass


# ------------------------------------------------------------------ secret-scan
def config_list(conf_path: str) -> int:
    """列出全部 [section].key = value（脱敏已知敏感键）。"""
    import configparser
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(conf_path, encoding="utf-8")
    for sec in cp.sections():
        for k, v in cp.items(sec):
            print("[%s] %s = %s" % (sec, k, v))
    return 0


def secret_scan(path: str = ".", args: Optional[List[str]] = None) -> int:
    """转发到 release/secret_scan.py；定位失败时给明确提示。"""
    cands = ["/opt/agentstack/release/secret_scan.py",
             os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          os.pardir, "release", "secret_scan.py")]
    for c in cands:
        if os.path.exists(c):
            cmd = [sys.executable, c, "--path", path] + (args or [])
            return subprocess.call(cmd)
    print("secret_scan.py 未找到（release/secret_scan.py）", file=sys.stderr)
    return EX_CONFIG


# ------------------------------------------------------------------ egress 白名单
def egress_list(conf_path: str = DEFAULT_CONF) -> List[str]:
    allow_file = _read_conf(conf_path).get("egress", {}).get("allow_file",
                                                             "/etc/agentstack/egress-allow.txt")
    try:
        with open(allow_file, encoding="utf-8") as f:
            return [d.strip() for d in f.read().splitlines() if d.strip() and not d.strip().startswith("#")]
    except Exception:
        return []


def egress_add(domains: List[str], conf_path: str = DEFAULT_CONF) -> int:
    allow_file = _read_conf(conf_path).get("egress", {}).get("allow_file",
                                                             "/etc/agentstack/egress-allow.txt")
    cur = egress_list(conf_path)
    new = list(cur)
    for d in domains:
        if d not in new:
            new.append(d)
    os.makedirs(os.path.dirname(allow_file), exist_ok=True)
    with open(allow_file, "w", encoding="utf-8") as f:
        f.write("\n".join(new) + "\n")
    os.chmod(allow_file, 0o640)
    print("退出白名单已有 %d 项，新增 %d 项" % (len(cur), len(new) - len(cur)))
    # 通知出口代理 reload（若在跑）；docker 缺失/代理未起属可接受，绝不抛异常
    try:
        subprocess.run(["docker", "exec", "agent-egress", "kill", "-HUP", "1"],
                       capture_output=True, timeout=5)
    except Exception:
        pass
    return 0


def egress_remove(domains: List[str], conf_path: str = DEFAULT_CONF) -> int:
    cur = egress_list(conf_path)
    new = [d for d in cur if d not in domains]
    allow_file = _read_conf(conf_path).get("egress", {}).get("allow_file",
                                                             "/etc/agentstack/egress-allow.txt")
    with open(allow_file, "w", encoding="utf-8") as f:
        f.write("\n".join(new) + "\n")
    print("退出白名单现有 %d 项，删除 %d 项" % (len(new), len(cur) - len(new)))
    try:
        subprocess.run(["docker", "exec", "agent-egress", "kill", "-HUP", "1"],
                       capture_output=True, timeout=5)
    except Exception:
        pass
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="agentstack-ctl", description="AgentStackDyno 运维 CLI")
    ap.add_argument("--conf", default=os.environ.get("AGENTSTACK_CONF") or DEFAULT_CONF)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_h = sub.add_parser("health")
    p_h.add_argument("--component")
    p_h.add_argument("--json", action="store_true")

    p_cfg = sub.add_parser("config")
    p_cfg.add_argument("op", choices=["list", "get", "set"], help="list=列出全部段键；get=读；set=写")
    p_cfg.add_argument("args", nargs="*", help="get: <section.key>；set: <section> <key> <value>")

    sub.add_parser("egress-list")
    p_ea = sub.add_parser("egress-add")
    p_ea.add_argument("domains", nargs="+")
    p_er = sub.add_parser("egress-remove")
    p_er.add_argument("domains", nargs="+")

    p_ss = sub.add_parser("secret-scan")
    p_ss.add_argument("--path", default=".")
    p_ss.add_argument("--json", action="store_true")
    p_ss.add_argument("--baseline")

    a = ap.parse_args(argv)
    if a.cmd == "health":
        return health(a.component, a.json)
    if a.cmd == "egress-list":
        print("\n".join(egress_list(a.conf)))
        return 0
    if a.cmd == "egress-add":
        return egress_add(a.domains, a.conf)
    if a.cmd == "egress-remove":
        return egress_remove(a.domains, a.conf)
    if a.cmd == "config":
        if a.op == "list":
            return config_list(a.conf)
        if a.op == "get":
            if not a.args:
                print("用法: config get <section.key>", file=sys.stderr)
                return 2
            return config_get(a.args[0], a.conf)
        if a.op == "set":
            # 兼容两种写法：`config set <section> <key> <value>` 与 `config set <section.key> <value>`
            if len(a.args) >= 3:
                return config_set(a.args[0], a.args[1], a.args[2], a.conf)
            if len(a.args) == 2 and "." in a.args[0]:
                sec, k = a.args[0].split(".", 1)
                return config_set(sec, k, a.args[1], a.conf)
            print("用法: config set <section> <key> <value>（或 config set <section.key> <value>）",
                  file=sys.stderr)
            return 2
    if a.cmd == "secret-scan":
        args = ["--json"] if a.json else []
        if a.baseline:
            args += ["--baseline", a.baseline]
        return secret_scan(a.path, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
