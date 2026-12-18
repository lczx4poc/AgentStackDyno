#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""contract_check.py — 契约校验器（v4.3 服务契约范式）

用法::

    python3 -m engine.contract_check contracts/
    python3 -m engine.contract_check contracts/ --json
    python3 -m engine.contract_check contracts/ --strict   # 警告也当失败

为什么要有它：契约从「角色」粒度升到「服务」粒度后，能不能起得来、怎么起、
起在哪、挂了谁知道，全写在 service 段里。这些字段缺一个，plan 阶段看不出来，
部署到目标机才炸。校验器把这类错误挡在 plan 之前。

规则编号与契约文档 contracts/_schema.md 一一对应：

通用（C）
  C1 apiVersion ∈ {contract/v1, contract/v2}，name / version 必填
  C2 depends / soft_depends / planned_depends 必须指向已定义的契约
  C3 同节点（default_placement 相同）的 service 端口不得冲突
服务（S，仅 contract/v2）
  S1 带 service 段必须是 contract/v2；v1 不得带 service
  S2 service.kind ∈ {mcp, http, exec}
  S3 service.lifecycle 必须含 install / start / stop / destroy
  S4 transport.type ∈ {stdio, streamable_http}
  S5 streamable_http 必须给 port（1024~65535）与 path
  S6 stdio 必须配 health.type=exec（「只有 stdio、没有 healthcheck」直接拒）
  S7 streamable_http 必须配 health.type=http，且 health.url 含端口
  S8 replicas.min ≥ 1、max ≥ min；max > 1 时 discovery.register 必须为 true
"""
from __future__ import annotations

import argparse
import json
import os
import sys

try:
    import yaml
except ImportError:  # pragma: no cover - 引擎侧一定装
    sys.exit("需要 PyYAML：pip install pyyaml")

API_VERSIONS = ("contract/v1", "contract/v2")
KINDS = ("mcp", "http", "exec")
TRANSPORTS = ("stdio", "streamable_http")
LIFECYCLE_REQUIRED = ("install", "start", "stop", "destroy")


class Report:
    def __init__(self):
        self.errors = []
        self.warnings = []

    def err(self, name, code, msg):
        self.errors.append({"contract": name, "code": code, "msg": msg})

    def warn(self, name, code, msg):
        self.warnings.append({"contract": name, "code": code, "msg": msg})

    @property
    def ok(self):
        return not self.errors


def load_dir(path):
    out = {}
    for fn in sorted(os.listdir(path)):
        if not fn.endswith((".yaml", ".yml")):
            continue
        with open(os.path.join(path, fn), encoding="utf-8") as f:
            c = yaml.safe_load(f) or {}
        name = c.get("name") or os.path.splitext(fn)[0]
        c["_file"] = fn
        out[name] = c
    return out


def _check_common(contracts, rp):
    for name, c in contracts.items():
        av = c.get("apiVersion")
        if av not in API_VERSIONS:
            rp.err(name, "C1", "apiVersion 必须是 %s，当前 %r" % ("/".join(API_VERSIONS), av))
        if not c.get("version"):
            rp.warn(name, "C1", "缺少 version（契约自身版本号，用于灰度期并存）")
        for key in ("depends", "soft_depends", "planned_depends"):
            for d in c.get(key) or []:
                if d not in contracts:
                    rp.err(name, "C2", "%s 指向未定义契约 %r" % (key, d))


def _check_ports(contracts, rp):
    """同节点端口冲突。节点键用 default_placement（缺省视为 orchestrator）。"""
    used = {}
    for name, c in contracts.items():
        svc = c.get("service") or {}
        tr = svc.get("transport") or {}
        port = tr.get("port")
        if not port:
            continue
        node = c.get("default_placement") or "orchestrator"
        key = (node, int(port))
        if key in used:
            rp.err(name, "C3", "端口 %s 与 %s 在节点 %s 上冲突" % (port, used[key], node))
        else:
            used[key] = name


def _check_service(name, c, rp):
    svc = c.get("service")
    if svc is None:
        return
    av = c.get("apiVersion")
    if av != "contract/v2":
        rp.err(name, "S1", "带 service 段的契约必须 apiVersion: contract/v2，当前 %r" % av)
    if not isinstance(svc, dict):
        rp.err(name, "S2", "service 段必须是对象")
        return

    kind = svc.get("kind")
    if kind not in KINDS:
        rp.err(name, "S2", "service.kind 必须是 %s，当前 %r" % ("/".join(KINDS), kind))

    lc = svc.get("lifecycle")
    if not isinstance(lc, list):
        rp.err(name, "S3", "service.lifecycle 必须是列表（动作名），当前 %r" % (lc,))
    else:
        missing = [x for x in LIFECYCLE_REQUIRED if x not in lc]
        if missing:
            rp.err(name, "S3", "service.lifecycle 缺动作: %s" % ", ".join(missing))

    tr = svc.get("transport")
    if not isinstance(tr, dict):
        rp.err(name, "S4", "service.transport 必须是对象（缺 transport 直接拒）")
        return
    ttype = tr.get("type")
    if ttype not in TRANSPORTS:
        rp.err(name, "S4", "transport.type 必须是 %s，当前 %r" % ("/".join(TRANSPORTS), ttype))

    health = svc.get("health") or c.get("healthcheck") or {}
    htype = (health or {}).get("type")

    if ttype == "streamable_http":
        port = tr.get("port")
        if not isinstance(port, int) or not (1024 <= port <= 65535):
            rp.err(name, "S5", "streamable_http 必须给 1024~65535 的 port，当前 %r" % (port,))
        if not str(tr.get("path") or "").startswith("/"):
            rp.err(name, "S5", "streamable_http 必须给以 / 开头的 path，当前 %r" % (tr.get("path"),))
        if htype != "http":
            rp.err(name, "S7", "streamable_http 必须配 health.type=http（当前 %r）" % htype)
        elif port and str(port) not in str(health.get("url") or ""):
            rp.warn(name, "S7", "health.url 未含服务端口 %s，健康判据可能打错地址" % port)
    elif ttype == "stdio":
        if htype != "exec":
            rp.err(name, "S6", "stdio 传输必须配 health.type=exec（当前 %r）——"
                                "没有健康判据的 stdio 服务故障时表现为静默降级" % htype)

    reps = svc.get("replicas") or {}
    if reps:
        lo, hi = reps.get("min", 1), reps.get("max", reps.get("min", 1))
        if not isinstance(lo, int) or lo < 1:
            rp.err(name, "S8", "replicas.min 必须 ≥ 1，当前 %r" % (lo,))
        if not isinstance(hi, int) or (isinstance(lo, int) and hi < lo):
            rp.err(name, "S8", "replicas.max 必须 ≥ replicas.min，当前 %r / %r" % (hi, lo))
        disc = svc.get("discovery") or {}
        if isinstance(hi, int) and hi > 1 and not disc.get("register"):
            rp.err(name, "S8", "replicas.max > 1 时 discovery.register 必须为 true"
                               "（多实例必须能被寻址）")

    disc = svc.get("discovery") or {}
    if disc.get("register") and not (disc.get("tools") or kind in ("http", "exec")):
        rp.warn(name, "S7", "discovery 登记但未声明 tools 能力，编排器无法按能力筛选")


def check(contracts_dir):
    rp = Report()
    contracts = load_dir(contracts_dir)
    if not contracts:
        rp.err("-", "C1", "目录内没有契约文件: %s" % contracts_dir)
        return rp, contracts
    _check_common(contracts, rp)
    for name, c in contracts.items():
        _check_service(name, c, rp)
    _check_ports(contracts, rp)
    return rp, contracts


def main(argv=None):
    ap = argparse.ArgumentParser(description="AgentStackDyno 契约校验器（v4.3）")
    ap.add_argument("dir", nargs="?", default="contracts", help="契约目录（默认 contracts/）")
    ap.add_argument("--json", action="store_true", help="JSON 输出（供 plan/CI 消费）")
    ap.add_argument("--strict", action="store_true", help="警告也视为失败")
    a = ap.parse_args(argv)

    rp, contracts = check(a.dir)
    ok = rp.ok and not (a.strict and rp.warnings)

    if a.json:
        print(json.dumps({"ok": ok, "contracts": len(contracts),
                          "errors": rp.errors, "warnings": rp.warnings},
                         ensure_ascii=False, indent=1))
    else:
        served = [n for n, c in contracts.items() if c.get("service")]
        print("契约校验：%d 份契约，其中 %d 份带 service 段（%s）"
              % (len(contracts), len(served), ", ".join(served) or "-"))
        for e in rp.errors:
            print("  [FAIL][%s] %-16s %s" % (e["code"], e["contract"], e["msg"]))
        for w in rp.warnings:
            print("  [WARN][%s] %-16s %s" % (w["code"], w["contract"], w["msg"]))
        print("结论：%s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
