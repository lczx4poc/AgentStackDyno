# -*- coding: utf-8 -*-
"""v4.2：code 载荷新鲜度强校验 + 引擎/契约自刷新（engine/components/_fresh.py）

背景（第二集群真实安装实证）：除 portal（v3.55 已改强校验）外，各组件
code/files 步骤 check 均为存在性判断，升级场景"已满足，跳过"静默保留旧代码
（实测 5 处 v3.8 stale：orchestrator-app/chatui/沙箱桥/mock 三模块）。
本模块提供：
  - tree_ready(): 子包 vs 在役目录树逐字节强校验（check 工厂）
  - engine_refresh_b64(): install 前引擎/契约自刷新脚本（cli.py 调用）
"""
import base64

# 远端 python3 探测：release/code/<pkg> 解包与 <live>/<prefix> 逐文件 cmp。
# 在役多余文件（运行时生成物）不参与校验；子包缺失/异常 = STALE。
_TREE_PROBE = '''import os, tarfile, tempfile, shutil
pkg, live_root, prefix = %(pkg)r, %(live_root)r, %(prefix)r
ignore = set(%(ignore)r)
d = tempfile.mkdtemp(prefix="asdfresh_")
try:
    with tarfile.open(pkg) as t:
        t.extractall(d)
    base = os.path.join(d, prefix) if prefix else d
    if not os.path.isdir(base):
        print("STALE probe: prefix missing in pkg")
        raise SystemExit
    bad = []
    for root, _dirs, files in os.walk(base):
        for fn in files:
            p = os.path.join(root, fn)
            rel = os.path.relpath(p, base)
            if rel in ignore:
                continue
            # 语义：install = tar xzf -C live_root，包成员 <prefix>/<rel>
            # → 在役文件 = live_root/prefix/rel（prefix 为空时退化为 live_root/rel）
            lp = os.path.join(live_root, prefix, rel) if prefix \\
                else os.path.join(live_root, rel)
            if not os.path.isfile(lp):
                bad.append("missing:" + rel)
            else:
                with open(p, "rb") as f1, open(lp, "rb") as f2:
                    if f1.read() != f2.read():
                        bad.append("diff:" + rel)
            if len(bad) >= 5:
                break
        if len(bad) >= 5:
            break
    print("FRESH" if not bad else "STALE " + ";".join(bad))
finally:
    shutil.rmtree(d, ignore_errors=True)
'''

# 远端引擎自刷新：engine.tar.gz 全部顶层成员（engine/ contracts/ auditlib/）
# vs /opt/agentstack 对应树逐字节比对，有差 → 覆盖解包（运行时文件保留）。
_ENGINE_REFRESH = '''import tarfile, os, tempfile, shutil
pkg, live_root = %(pkg)r, %(live_root)r
d = tempfile.mkdtemp(prefix="asdengrf_")
try:
    with tarfile.open(pkg) as t:
        t.extractall(d)
    bad = []
    for root, _dirs, files in os.walk(d):
        for fn in files:
            p = os.path.join(root, fn)
            rel = os.path.relpath(p, d)
            lp = os.path.join(live_root, rel)
            if not os.path.isfile(lp):
                bad.append(rel)
            else:
                with open(p, "rb") as f1, open(lp, "rb") as f2:
                    if f1.read() != f2.read():
                        bad.append(rel)
    if not bad:
        print("FRESH")
        raise SystemExit
    with tarfile.open(pkg) as t:
        t.extractall(live_root)
    print("REFRESHED %%d" %% len(bad))
finally:
    shutil.rmtree(d, ignore_errors=True)
'''


def tree_b64(release, code_pkg, live_root, prefix="", ignore=()):
    pkg = release.rstrip("/") + "/code/" + code_pkg
    src = _TREE_PROBE % {"pkg": pkg, "live_root": live_root.rstrip("/"),
                         "prefix": prefix.strip("/"), "ignore": tuple(ignore)}
    return base64.b64encode(src.encode()).decode()


def tree_ready(release, code_pkg, live_root, prefix="", ignore=()):
    """check 工厂：release/code/<code_pkg>（成员 <prefix>/...）与
    <live_root>/<prefix>/... 逐字节一致才 ready——与 install 的
    `tar xzf -C live_root` 语义严格对应。在役多余文件不校验；
    ignore 豁免运行时再生成物（rel 路径元组，v4.2）；
    子包缺失/解开异常 = 不 ready。"""
    b64 = tree_b64(release, code_pkg, live_root, prefix, ignore)

    def ready(c):
        rc, out, _ = c.run("echo %s | base64 -d | python3 -W ignore" % b64, timeout=300)
        return out.strip().startswith("FRESH")

    return ready


def engine_refresh_b64(release="/opt/agentstack/release",
                       live_root="/opt/agentstack"):
    pkg = release.rstrip("/") + "/code/engine.tar.gz"
    src = _ENGINE_REFRESH % {"pkg": pkg, "live_root": live_root.rstrip("/")}
    return base64.b64encode(src.encode()).decode()
