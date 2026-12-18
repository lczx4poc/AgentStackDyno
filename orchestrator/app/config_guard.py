#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# secret-scan: allow-file KNOWN-WEAK  （本文件是"历史弱口令"检测表本身，必须持有该字面量）
"""config_guard — 配置分级与启动守卫（v4.1）

为什么需要它
------------
v3.8 及以前，"配置缺失"被两层兜底掩盖住了：
  1) 代码里写死默认值：graph.py 的 SKILL_PG_DSN 兜底到 `...user=agent password=<WEAK_DEFAULT>`，
     skill_setup.py 的 PG_DSN 同样写死；
  2) 装配脚本用 sed 把 change_me_* 占位符替换成随机值。
两轮脱敏之后 (1) 的一部分默认值被直接抹掉、(2) 的 sed 规则却还在，
结果是"进程能起来、日志也正常"，但连的是错库 / 弱口令 / 根本没生效的子系统。
守卫把配置显式分三级，让"缺什么、降了什么级"在启动那一秒就摊开：

  A 必需       缺失或仍是占位符 → 拒绝启动，退出码 78（EX_CONFIG）
              为什么是 78 而不是 1：systemd 视 78 为配置错误，按 RestartPreventExitStatus
              可避免"配置错 → 崩溃 → 无限重启 → 日志刷爆"的雪崩。
  B 可选子系统  缺失 → 关闭该子系统 + WARN，主流程继续（可观测、技能检索等）
  C 可默认      有安全内置默认值，允许静默补齐（采样参数、端口、阈值）

prod 档（AGENT_PROFILE=prod，默认）下，标了 prod_required 的 B 级项升级为 A：
开发机可以少配几项，生产包不该带着"技能检索静默关闭"上线——那会同时关掉
security-compliance 的关键词强制注入，属于安全隐患而非功能缺失。

用法
----
    from config_guard import cfg, enforce

    enforce("orchestrator")          # 进程入口第一件事，必须在 import graph 之前
                                     # （graph.py 在模块级就读环境变量）

    dsn  = cfg.require("SKILL_PG_DSN")     # A 级，缺失抛 ConfigError
    dsn  = cfg.optional("SKILL_PG_DSN")    # B 级，缺失返回 None（降级已记账）
    temp = cfg.get("AGENT_TEMPERATURE")    # C 级，返回默认值

CLI
---
    python3 config_guard.py --component orchestrator
    python3 config_guard.py --component orchestrator --json
    python3 config_guard.py --all --json
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Callable, Dict, List, Optional

EX_CONFIG = 78          # sysexits.h: EX_CONFIG
PROFILES = ("prod", "dev")

# 已知占位符 / 历史泄漏值。值等于其中任一项即视为"没配"。
# ExampleWeakPwd2026 是 v3.8 源码里真实出现的弱口令，出现在任何环境都按 A 级失败处理。
PLACEHOLDERS = (
    "change_me", "change_me_pg_password", "change_me_internal_token",
    "change_me_langfuse_pg", "Change_Me@2026", "sk-change_me",
    "ExampleWeakPwd2026", "your-model-name", "changeme", "password",
)
# 模板里合法的、给人看的占位写法（<PG_PASSWORD> / ${VAR} / {{ var }}）也算未配置
PLACEHOLDER_PREFIXES = ("<", "${", "{{")


class ConfigError(RuntimeError):
    """A 级配置缺失或非法。调用方应让进程以 78 退出，而不是吞掉继续跑。"""

    def __init__(self, component: str, problems: List[str]):
        self.component = component
        self.problems = problems
        super().__init__(
            "[%s] 配置校验失败（%d 项）：\n  - %s"
            % (component, len(problems), "\n  - ".join(problems)))


# ---------------------------------------------------------------- 校验器
def _v_any(v: str) -> Optional[str]:
    return None if v.strip() else "不能为空"


def _v_url(v: str) -> Optional[str]:
    if not v.strip():
        return "不能为空"
    if not (v.startswith("http://") or v.startswith("https://")):
        return "必须是 http:// 或 https:// 开头"
    return None


def _v_url_list(v: str) -> Optional[str]:
    parts = [x.strip() for x in v.split(",") if x.strip()]
    if not parts:
        return "不能为空"
    for p in parts:
        if not (p.startswith("http://") or p.startswith("https://")):
            return "逗号分隔的每一项都必须是 http(s):// 开头（当前非法项: %s）" % p
    return None


def _v_redis(v: str) -> Optional[str]:
    if not v.strip():
        return "不能为空"
    if not (v.startswith("redis://") or v.startswith("rediss://") or v.startswith("unix://")):
        return "必须是 redis:// / rediss:// / unix:// 开头"
    return None


def _v_dsn(v: str) -> Optional[str]:
    """接受 libpq 关键字串（host=... port=...）或 postgresql:// URI。"""
    s = v.strip()
    if not s:
        return "不能为空"
    ok = s.startswith(("postgresql://", "postgres://")) or ("host=" in s and "dbname=" in s)
    return None if ok else "必须是 postgresql:// URI 或含 host=/dbname= 的 libpq 连接串"


def _v_port(v: str) -> Optional[str]:
    try:
        n = int(v)
    except ValueError:
        return "必须是整数端口"
    return None if 1 <= n <= 65535 else "端口超出 1-65535"


def _v_token_24(v: str) -> Optional[str]:
    if len(v.strip()) < 24:
        return "长度不足 24（弱令牌，易被穷举）"
    return None


def _v_float(lo: float, hi: float) -> Callable[[str], Optional[str]]:
    def _f(v: str) -> Optional[str]:
        try:
            x = float(v)
        except ValueError:
            return "必须是数字"
        return None if lo <= x <= hi else "必须在 [%s, %s] 区间" % (lo, hi)
    return _f


def _v_int_min(lo: int) -> Callable[[str], Optional[str]]:
    def _f(v: str) -> Optional[str]:
        try:
            x = int(v)
        except ValueError:
            return "必须是整数"
        return None if x >= lo else "必须 >= %d" % lo
    return _f


# ---------------------------------------------------------------- 规格表
class Item:
    __slots__ = ("name", "level", "desc", "default", "secret",
                 "prod_required", "validator", "degrade")

    def __init__(self, name: str, level: str, desc: str, default: Optional[str] = None,
                 secret: bool = False, prod_required: bool = False,
                 validator: Optional[Callable[[str], Optional[str]]] = None,
                 degrade: str = ""):
        assert level in ("A", "B", "C"), level
        self.name = name
        self.level = level
        self.desc = desc
        self.default = default
        self.secret = secret
        self.prod_required = prod_required
        self.validator = validator
        self.degrade = degrade          # B 级缺失时，被关掉的是哪个子系统

    def effective_level(self, profile: str) -> str:
        if self.level == "B" and self.prod_required and profile == "prod":
            return "A"
        return self.level


SPECS: Dict[str, List[Item]] = {
    "orchestrator": [
        Item("MODEL_NAME", "A", "LiteLLM 网关里的模型别名（恒为 agent-main，物理模型不进代码）",
             validator=_v_any),
        Item("OPENAI_API_BASE", "A", "OpenAI 兼容入口（LiteLLM :4000/v1）", validator=_v_url),
        Item("OPENAI_API_KEY", "A", "网关主密钥（与 LITELLM_MASTER_KEY 同值）",
             secret=True, validator=_v_token_24),
        Item("INTERNAL_TOKEN", "A", "Portal→编排器的内部通道令牌",
             secret=True, validator=_v_token_24),

        Item("SKILL_PG_DSN", "B", "技能向量库连接串（skills 表，pgvector）",
             secret=True, prod_required=True, validator=_v_dsn,
             degrade="技能检索 + 危险动作关键词强制注入（security-compliance）"),
        Item("SKILL_EMB_URL", "C", "bge 向量服务地址",
             default="http://127.0.0.1:8081/v1/embeddings", validator=_v_url),
        Item("LANGFUSE_PUBLIC_KEY", "B", "Langfuse 公钥",
             secret=True, degrade="Langfuse 链路追踪"),
        Item("LANGFUSE_SECRET_KEY", "B", "Langfuse 私钥",
             secret=True, degrade="Langfuse 链路追踪"),
        Item("LANGFUSE_HOST", "B", "Langfuse 地址",
             validator=_v_url, degrade="Langfuse 链路追踪"),

        Item("SANDBOX_URL", "C", "沙箱执行端点，逗号分隔支持多节点轮询",
             default="http://127.0.0.1:8100/run", validator=_v_url_list),
        Item("REDIS_URL", "C", "会话历史存储（缺失即单轮，多轮降级）",
             default="redis://127.0.0.1:6379/0", validator=_v_redis),
        Item("AGENT_TEMPERATURE", "C", "采样温度（默认 0 = 确定性，基线可复现）",
             default="0", validator=_v_float(0.0, 2.0)),
        Item("AGENT_TOP_P", "C", "核采样", default="1", validator=_v_float(0.0, 1.0)),
        Item("MAX_OUTPUT_TOKENS", "C", "单次输出上限", default="32768",
             validator=_v_int_min(256)),
        Item("SKILL_THRESHOLD", "C", "技能 top-1 命中阈值", default="0.5",
             validator=_v_float(0.0, 1.0)),
    ],
    "portal": [
        Item("INTERNAL_TOKEN", "A", "Portal 代理 /task 时必须携带的内部令牌"
             "（取自 orchestrator/.env，缺失则所有任务 401）",
             secret=True, validator=_v_token_24),
        Item("PORT", "C", "Portal 监听端口", default="8200", validator=_v_port),
        Item("BIND", "C", "Portal 监听地址", default="0.0.0.0", validator=_v_any),
    ],
    "skill_setup": [
        Item("PG_DSN", "A", "skills 表所在库（--dsn 或 SKILL_PG_DSN）",
             secret=True, validator=_v_dsn),
        Item("EMB_URL", "C", "bge 向量服务地址",
             default="http://127.0.0.1:8081/v1/embeddings", validator=_v_url),
    ],
}


def _rollout_phase() -> str:
    """灰度阶段（设计 12.1）：AGENTSTACK_ROLLOUT_PHASE > [security].rollout_phase > 默认 B。
    仅 A（观测期）/B（强制期）两个取值；其它按 B 处理（默认强制）。"""
    env = (os.environ.get("AGENTSTACK_ROLLOUT_PHASE") or "").strip().upper()
    if env in ("A", "B"):
        return env
    conf = "/etc/agentstack/agentstack.conf"
    try:
        import configparser as _cp
        cp = _cp.ConfigParser()
        cp.read(conf, encoding="utf-8")
        if cp.has_section("security") and cp.has_option("security", "rollout_phase"):
            v = (cp.get("security", "rollout_phase") or "").strip().upper()
            if v in ("A", "B"):
                return v
    except Exception:
        pass
    return "B"


def _looks_like_placeholder(v: str) -> bool:
    s = v.strip()
    if not s:
        return False
    low = s.lower()
    if any(low == p.lower() for p in PLACEHOLDERS):
        return True
    if s.startswith(PLACEHOLDER_PREFIXES):
        return True
    # sk-change_me / change_me_pg_password 这类"带头尾拼接的占位符"
    return any(p.lower() in low for p in ("change_me", "changeme"))


def redact(item: Item, value: str) -> str:
    """日志里只允许出现长度与是否为空，绝不出现明文。"""
    if not item.secret:
        return value
    return "***" if value else "(空)"


class _Report:
    def __init__(self, component: str, profile: str):
        self.component = component
        self.profile = profile
        self.rows: List[dict] = []
        self.problems: List[str] = []
        self.degraded: List[str] = []

    def add(self, item: Item, status: str, value: str, note: str = ""):
        self.rows.append({
            "name": item.name,
            "level": item.effective_level(self.profile),
            "declared": item.level,
            "status": status,          # ok | default | degrade | missing | invalid
            "value": redact(item, value),
            "secret": item.secret,
            "note": note,
        })

    def as_dict(self) -> dict:
        return {"component": self.component, "profile": self.profile,
                "ok": not self.problems, "problems": self.problems,
                "degraded": self.degraded, "items": self.rows}


class Guard:
    """进程级单例。enforce() 之后所有 get/require 都走同一份快照，
    避免"启动时校验过、运行中又读到别的值"的不一致。"""

    def __init__(self):
        self._report: Optional[_Report] = None
        self._values: Dict[str, str] = {}
        self._items: Dict[str, Item] = {}
        self._profile = "prod"

    # ---- 内部：按规格解析单条 ----
    def _resolve(self, item: Item, source: Dict[str, str], rep: _Report) -> Optional[str]:
        raw = source.get(item.name)
        lvl = item.effective_level(rep.profile)

        if raw is None or not str(raw).strip():
            if item.default is not None:
                rep.add(item, "default", item.default, "使用内置默认")
                return item.default
            if lvl == "A":
                msg = "%s（%s）未配置%s" % (
                    item.name, item.desc,
                    "；生产档必需，请在 orchestrator/.env 或 /etc/agentstack 下的 env 文件补全"
                    if item.prod_required else "")
                rep.problems.append(msg)
                rep.add(item, "missing", "")
                return None
            _d = "%s → 未配置" % (item.degrade or item.name)
            if _d not in rep.degraded:      # 同一子系统有多项时只提示一次
                rep.degraded.append(_d)
            rep.add(item, "degrade", "", "子系统已关闭：%s" % (item.degrade or item.name))
            return None

        val = str(raw)
        is_ph = _looks_like_placeholder(val)
        if is_ph:
            if rep.profile == "prod":
                rep.problems.append(
                    "%s 仍是占位符/已知弱口令 %r —— prepare_components.sh 的替换没生效，"
                    "或该值被手工回填成了模板值" % (item.name, val if not item.secret else "***"))
                rep.add(item, "invalid", val, "占位符")
                return None
            rep.add(item, "ok", val, "开发档：占位符放行")
            # 开发档连占位符一起放行，不再用长度/URI 规则二次否决——
            # 否则"放行占位符"这条规则等于白写（弱口令必然过不了 token 长度校验）
            return val
        else:
            rep.add(item, "ok", val)

        if item.validator:
            err = item.validator(val)
            if err:
                rep.problems.append("%s 非法：%s（当前值已脱敏）" % (item.name, err))
                rep.add(item, "invalid", val, err)
                return None
        return val

    def enforce(self, component: str, source: Optional[Dict[str, str]] = None,
                profile: Optional[str] = None, strict: Optional[bool] = None,
                quiet: bool = False) -> _Report:
        """校验一个组件的全部配置项。

        strict: None=按 profile 决定；True=任何 problem 都退出；False=只报告不退出
        """
        if component not in SPECS:
            raise KeyError("未知组件 %r，可选：%s" % (component, ", ".join(sorted(SPECS))))
        prof = (profile or os.environ.get("AGENT_PROFILE") or "prod").strip().lower()
        if prof not in PROFILES:
            prof = "prod"

        rep = _Report(component, prof)
        src = dict(os.environ)
        if source:
            src.update({k: ("" if v is None else str(v)) for k, v in source.items()})

        for item in SPECS[component]:
            v = self._resolve(item, src, rep)
            if v is not None:
                self._values[item.name] = v
            self._items[item.name] = item

        self._report = rep
        self._profile = prof

        if not quiet:
            self._print_report(rep)

        # v4.1：两阶段灰度（设计 12.1）。A（观测期）下 A 级缺失不拒启——只打印显著
        # 警告并让健康检查如实报 fail，进程仍启动，给存量环境一个观察窗口，免误杀运维。
        # B（强制期，默认）保持原语义：A 级缺失 → 以 78 拒启。
        phase = _rollout_phase()
        if phase == "A":  # overrides chain: strict=True 仍强制执行
            if rep.problems and strict is not True:
                for p in rep.problems:
                    self._print_warn("[配置守卫][A阶段] " + p)
                self._report._problems = []
                # 仍记录 degraded，供 /health 判断配置不健康
                for p in rep.rows:
                    if p["status"] in ("missing", "invalid") and p["level"] == "A":
                        d = "%s 未配置（A 阶段放行，health=fail）" % p["name"]
                        if d not in rep.degraded:
                            rep.degraded.append(d)
                return rep

        fail = bool(rep.problems) if strict is None else (strict and bool(rep.problems))
        if fail:
            raise ConfigError(component, rep.problems)
        return rep

    def _print_warn(self, msg: str) -> None:
        print(msg, file=sys.stderr)

    def _print_report(self, rep: _Report) -> None:
        print("[配置守卫] component=%s profile=%s" % (rep.component, rep.profile))
        for r in rep.rows:
            mark = {"ok": " ", "default": "·", "degrade": "!", "missing": "X",
                    "invalid": "X"}[r["status"]]
            tail = ""
            if r["status"] == "default":
                tail = "  (默认)"
            elif r["status"] == "degrade":
                tail = "  (降级: %s)" % r["note"]
            elif r["status"] == "invalid":
                tail = "  (%s)" % r["note"]
            print("  %s %s %-20s = %s%s" % (mark, r["level"], r["name"], r["value"], tail))
        for d in rep.degraded:
            print("[配置守卫][WARN] 子系统关闭：%s" % d)
        for p in rep.problems:
            print("[配置守卫][FAIL] %s" % p)
        print("[配置守卫] 结论：%s" % ("通过" if not rep.problems else "拒绝启动（exit %d）" % EX_CONFIG))

    # ---- 便捷读值 ----
    def _lookup(self, name: str) -> Item:
        for items in SPECS.values():
            for it in items:
                if it.name == name:
                    return it
        raise KeyError("未登记的配置项 %r（请先在 SPECS 里声明，不要直接读 os.environ）" % name)

    def get(self, name: str, default: Any = None) -> Optional[str]:
        if name in self._values:
            return self._values[name]
        item = self._lookup(name)
        if item.default is not None:
            return item.default
        return default

    def optional(self, name: str) -> Optional[str]:
        return self._values.get(name)

    def require(self, name: str) -> str:
        v = self._values.get(name)
        if v is None:
            item = self._lookup(name)
            raise ConfigError(self._report.component if self._report else "?",
                              ["%s 未配置或非法（%s）" % (name, item.desc)])
        return v

    @property
    def report(self) -> Optional[dict]:
        return self._report.as_dict() if self._report else None

    @property
    def profile(self) -> str:
        return self._profile


cfg = Guard()


def enforce(component: str, **kw) -> _Report:
    """模块级快捷入口：失败时直接 SystemExit(78)，让 systemd 看到配置错误。
    RestartPreventExitStatus=78 由 deploy/systemd/*.service 声明。"""
    try:
        return cfg.enforce(component, **kw)
    except ConfigError as e:
        print(str(e), file=sys.stderr)
        raise SystemExit(EX_CONFIG)


# ---------------------------------------------------------------- CLI
def _main(argv: List[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="配置分级校验（v4.1 启动守卫）")
    ap.add_argument("--component", action="append", default=[],
                    help="要校验的组件，可重复；与 --all 二选一")
    ap.add_argument("--all", action="store_true", help="校验全部组件")
    ap.add_argument("--profile", choices=PROFILES, help="覆盖 AGENT_PROFILE")
    ap.add_argument("--json", action="store_true", help="输出 JSON（供装配脚本消费）")
    a = ap.parse_args(argv)

    comps = list(SPECS) if a.all else a.component
    if not comps:
        ap.error("请用 --component <name> 或 --all")

    out, rc = [], 0
    for c in comps:
        try:
            rep = cfg.enforce(c, profile=a.profile, quiet=a.json)
            out.append(rep.as_dict())
        except ConfigError as e:
            rc = EX_CONFIG
            out.append({"component": c, "profile": cfg.profile, "ok": False,
                        "problems": e.problems, "degraded": [], "items": []})
            if not a.json:
                print(str(e), file=sys.stderr)
        except KeyError as e:
            print(str(e), file=sys.stderr)
            return 2

    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
