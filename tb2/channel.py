#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tb2.channel —— TB2 通道配置（4.2c / v4.2）

单一配置源：tb2/channel.json（控制台 :8301 界面化编辑），优先级：
  CLI 直接调用 tb2.run / tb2.gate 时 = 环境变量 > channel.json > 内建默认；
  控制台拉起的子进程 = channel.json 优先（界面所见即所跑，配置界面化的语义）。
harness/run 原有 env 读取语义不变，本模块只产出 env 映射，不反向侵入。

channel.json 不随部署载荷走（构建机本地状态，同 TB2 任务体/uv 资产口径），
首次使用直接落内建默认。
"""
from __future__ import annotations

import json
import os

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "channel.json")

# (key, env, default, 说明) —— 控制台配置表单与 env 映射共用这一张表
FIELDS = [
    ("tasks_dir",   "TB2_TASKS",       "/home/tb2",
     "TB2 任务体目录（含各题 task.toml / environment / solution / tests）"),
    ("uvbin",       "TB2_UVBIN",       "/home/tb2/uvbin",
     "uv 0.9.5 二进制目录（判分层 curl 安装器空转的预置位）"),
    ("docker_host", "TB2_DOCKER_HOST", "192.0.2.10",
     "docker 宿主机 IP（agent 模式 SSH 桥接目标，写进 agent 任务书）"),
    ("pip_mirror",  "TB2_PIP_MIRROR",  "https://mirrors.aliyun.com/pypi/simple/",
     "判分期 pip 镜像（solve 慢装治理）"),
    ("verify_poll", "TB2_VERIFY_POLL", "",
     "判分轮询上限秒；留空 = 用任务 verifier_timeout_sec"),
    ("solve_poll",  "TB2_SOLVE_POLL",  "900",
     "oracle solve 轮询上限秒"),
]

DEFAULTS = {k: d for k, _, d, _ in FIELDS}
KEYS = list(DEFAULTS)


def load():
    """读 channel.json（缺失/损坏 → 内建默认），返回完整配置 dict。"""
    cfg = dict(DEFAULTS)
    if os.path.exists(PATH):
        try:
            data = json.load(open(PATH, encoding="utf-8"))
            for k in KEYS:
                if data.get(k) not in (None, ""):
                    cfg[k] = str(data[k])
        except Exception:
            pass
    return cfg


def envmap(cfg=None):
    """配置 → 子进程 env（仅非空值设置；verify_poll 留空 = 不设，回任务值）。"""
    cfg = cfg or load()
    env = {}
    for key, envname, _d, _desc in FIELDS:
        v = str(cfg.get(key, "") or "").strip()
        if v != "":
            env[envname] = v
    return env


def save(cfg):
    """保存配置（只收白名单键，其余丢弃），返回规范化后的 dict。"""
    data = {k: str(cfg.get(k, "") or "").strip() for k in KEYS}
    json.dump(data, open(PATH, "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    return data
