#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tb2 —— Terminal Bench 2 权威测试集接入（4.2b / v4.2）

平行权威口径（roadmap 4.2b 专章）：
- TB2 任务不并入自产判据 DSL，不走 taskrun 判分；reward 由 TB2 隐藏测试套件
  （tests/test.sh -> /logs/verifier/reward.txt，0/1 二元）给出，本包只做
  装载、执行桥接与结果回收。
- 版本门禁（4.2b 起）增加"TB2 保留集通过率不回退"，与回环套件分列报表。

模块组成
--------
  manifest.py   task.toml 轻量解析（py3.10 无 tomllib，只取所需字段）
  harness.py    Harbor 语义三阶段的 docker 落地：build -> run -> (agent|oracle)
                -> verify（含 uv 引导与镜像源替换，见 harness 模块说明）
  run.py        单题执行 CLI：python3 -m tb2.run --task <name> --mode oracle|agent
  selection.json  首批选型清单（12 题全零外网 + 分级依据）

离线策略（2026-10-30 试点实证）
------------------------------
  构建期：仅选 Dockerfile 无 apt/pip/git 且底镜像 python:3.13 的题（12 题），
          基础镜像经 docker.1ms.run 代理预拉后本地重打原名标签；
  判分期：test.sh 固定从 astral.sh 引导 uv -> 跳转 GitHub releases 下载二进制
          与受管 cpython（控制节点不可达）。处置=镜像源替换：uv 二进制取 PyPI 官方
          wheel（0.9.5，与 test.sh 固定版本一致）预置于 ~/.local/bin，
          verify 时以 curl shim 令安装器空转；uvx -p 3.13 直接用容器内解释器
          （py313 底题不再触发 cpython 下载），pytest 从 pypi.org 拉取（可达）。
          不修改判分文件与断言逻辑。
"""
