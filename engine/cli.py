"""deployctl —— AgentStackDyno v3.1 部署引擎入口

用法：
  python -m engine.cli --inventory <yaml> plan                  # 干跑：输出执行计划
  python -m engine.cli --inventory <yaml> install [--only X]    # 按拓扑序安装（--dry 干跑）
  python -m engine.cli --inventory <yaml> destroy [--only X]    # 逆序卸载（--dry 干跑）
  python -m engine.cli --inventory <yaml> status                # 台账状态
  python -m engine.cli --inventory <yaml> sync-images           # 部署载荷镜像 -> 内网 registry

约定：单机 inventory（1 节点）走本地通道；多机走控制节点 ssh 免密（控制节点公钥已在各节点）。
真实执行前必须先 plan 干跑核对。
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine import inv, planner, ledger, runner  # noqa: E402

DEFAULT_CONTRACTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "contracts")


def main():
    ap = argparse.ArgumentParser(prog="deployctl")
    ap.add_argument("--inventory", required=True)
    ap.add_argument("--contracts", default=DEFAULT_CONTRACTS)
    ap.add_argument("--ledger", default=None, help="状态台账 JSON 路径（默认 ./deploy_ledger.json）")
    ap.add_argument("--dry", action="store_true", help="干跑：只打印将执行的步骤")
    ap.add_argument("--yes", action="store_true",
                    help="非交互确认（Web 服务层调用）；等价 DEPLOY_YES=1，install 真实执行跳过 input 确认")
    ap.add_argument("--only", default=None, help="只处理指定组件")
    ap.add_argument("--exclude", default=None,
                    help="跳过指定组件（逗号分隔，如 --exclude portal；L2 保留门户在线用）")
    ap.add_argument("--tier", default="l1", choices=["l1"],
                    help="reset 档位：l1=轻量（清业务数据保组件）；l2=全量由部署向导编排（destroy+物理清理）")
    ap.add_argument("command", choices=["plan", "install", "destroy", "reset", "status", "sync-images"])
    args = ap.parse_args()

    I = inv.load(args.inventory)
    C = planner.load_contracts(args.contracts)
    L = ledger.Ledger(args.ledger or os.path.abspath("deploy_ledger.json"))
    order = planner.topo_order(C, I)
    CONF = load_conf()

    if args.command == "plan":
        print(f"inventory: {I['name']}（{len(I['nodes'])} 节点 / {len(I['placements'])} 放置"
              f" / {'单机本地通道' if I['standalone'] else '多机 ssh 通道'}）")
        print(f"安装顺序（拓扑，{len(order)} 组件）:")
        for i, name in enumerate(order, 1):
            c = C[name]
            node = next(p["node"] for p in I["placements"] if p["component"] == name)
            opt = "可选" if c.get("optional") else "必装"
            impl = "√" if runner.compreg.get_impl(name) else "占位"
            print(f"  {i:>2}. {name:<14} @{node:<9} {opt}  实现:{impl}")
            # 展示该组件步骤（占位组件跳过）
            comp_impl = runner.compreg.get_impl(name)
            if comp_impl is None:
                continue
        print("\n提示：install 前建议先 --dry 干跑；对现役环境执行 destroy 前务必核对台账。")
        return 0

    if args.command == "status":
        if not L.data["components"]:
            print("台账为空（尚未通过本引擎安装任何组件）")
        for name, info in L.data["components"].items():
            print(f"  {name:<14} @{info['node']:<9} v{info['contract_version']}  {info['installed_at']}  steps={','.join(info['steps_done'])}")
        return 0

    if args.command == "sync-images":
        return cmd_sync_images(I, C, L, args)

    if args.command == "install" and not args.dry and not args.yes and not os.environ.get("DEPLOY_YES"):
        confirm = input(f"将对 {I['name']} 真实执行 install（{len(order)} 组件），输入 yes 确认: ")
        if confirm.strip() != "yes":
            print("已取消。")
            return 1

    if args.command == "reset" and not args.dry and not args.yes and not os.environ.get("DEPLOY_YES"):
        confirm = input(f"将对 {I['name']} 执行 L1 轻量重置（清空全部业务数据，组件保留），输入 yes 确认: ")
        if confirm.strip() != "yes":
            print("已取消。")
            return 1

    kind = {"install": "install", "destroy": "destroy", "reset": "reset"}.get(
        args.command, "install" if args.command == "install" else "destroy")
    if args.command == "install" and not args.dry:
        _bootstrap_engine()
        _refresh_engines(I)
    bad = runner.execute(I, C, order, L, dry=args.dry, only=args.only, exclude=args.exclude,
                         kind=kind,
                         conf=CONF)
    if bad:
        print(f"\n结果: 在组件 {bad} 处失败（详见上方日志）")
        return 2
    if args.command == "install" and not args.dry:
        _ensure_cluster_json(I, C)
    print(f"\n结果: {'干跑' if args.dry else args.command} 全部完成 → PASS")
    return 0


def _bootstrap_engine():
    """v4.2：控制节点引擎自举。

    install 的执行者 engine.cli 自身可能落后于 release 载荷（换包流程只更新
    release/ 目录，在役 engine 不动——实证）。发现 cli.py 与包内不一致时，
    先解包 engine.tar.gz 刷新在役 engine/contracts（本进程以已加载的旧 cli
    逻辑继续驱动，但其后 import 的组件代码/_fresh 均为新版）；
    随后 _refresh_engines 以新引擎刷新其余节点。"""
    import hashlib
    import tarfile
    rel = "/opt/agentstack/release/code/engine.tar.gz"
    live_cli = "/opt/agentstack/engine/cli.py"
    try:
        with tarfile.open(rel) as t:
            pkg_md5 = hashlib.md5(t.extractfile("engine/cli.py").read()).hexdigest()
        if (not os.path.exists(live_cli)
                or hashlib.md5(open(live_cli, "rb").read()).hexdigest() != pkg_md5):
            with tarfile.open(rel) as t:
                t.extractall("/opt/agentstack")
            print("  [engine-bootstrap] 控制节点 engine/contracts 已自 release 载荷刷新")
        else:
            print("  [engine-bootstrap] engine 与 release 载荷一致")
    except Exception as e:
        print("  [engine-bootstrap] 跳过（%s）" % e)


def _refresh_engines(I):
    """v4.2：install 前各节点 engine/contracts 自刷新。

    从节点本地 release/code/engine.tar.gz 与 /opt/agentstack/engine 逐字节比对，
    有差即覆盖解包（engine/ contracts/ auditlib/ 随包更新，运行时文件保留）。
    第二集群实证双坑修复：①在役 contracts 缺新组件（无 Day-2 刷新）；
    ②数据节点无 engine（datastore schema 迁移需本机 import engine）。
    """
    from engine import transport
    from engine.components._fresh import engine_refresh_b64
    from engine.runner import _normalize_node
    b64 = engine_refresh_b64()
    nodes = I.get("nodes", {})
    items = (nodes.items() if isinstance(nodes, dict)
             else [(n.get("name"), n) for n in nodes])
    for name, info in items:
        node = _normalize_node(info if isinstance(info, dict) else None)
        rc, out, _ = transport.run(
            node, "echo %s | base64 -d | python3 -W ignore" % b64, 300, False)
        out = (out or "").strip()
        tail = out.splitlines()[-1] if out else "no-output"
        print("  [engine-refresh] %s: %s" % (name or "local", tail))


def _ensure_cluster_json(I, C):
    """v3.7：install 成功后派生 /etc/agentstack/cluster.json（Portal 拓扑/产物 API 依赖）。
    幂等：已存在不覆盖（向导/手工生成优先）。role 映射按组件 placements 推断。"""
    import json
    dest = "/etc/agentstack/cluster.json"
    try:
        with open(dest, encoding="utf-8") as f:
            json.load(f)
        return  # 已存在且合法
    except Exception:
        pass
    node_of = {}
    for p in I.get("placements", []):
        node_of.setdefault(p["component"], p["node"])
    role_map = [("orchestrator", "orch"), ("datastore", "data"),
                ("sandbox", "sandbox"), ("tracing", "obs"), ("observability", "obs")]
    nodes, seen = [], set()
    nds = I["nodes"]
    for comp, role in role_map:
        n = node_of.get(comp)
        if n is None:
            continue
        # v3.7 fix：inv.load 的 nodes 是 {name: info} dict（原实现按 list 迭代，首跑即崩）
        info = nds.get(n) if isinstance(nds, dict) else next(
            (x for x in nds if x.get("name") == n), None)
        if info and n not in seen:
            nodes.append({"name": n, "ip": info.get("ip", ""), "role": role})
            seen.add(n)
    if not nodes:
        return
    import os
    os.makedirs("/etc/agentstack", exist_ok=True)
    with open(dest, "w", encoding="utf-8") as f:
        json.dump({"nodes": nodes}, f, ensure_ascii=False, indent=2)
    print(f"  [派生] {dest} ← inventory {I['name']}（{len(nodes)} 节点）")


def cmd_sync_images(I, C, L, args):
    """部署载荷镜像分发流水线：tar -> load -> tag -> push 中央 registry（全内网）"""
    from engine.transport import run
    node = inv.node_of(I, "registry")
    if node is None:
        print("inventory 未放置 registry 组件")
        return 1
    opts = I.get("options", {}).get("registry", {})
    cfg = opts.get("config", {})
    release_dir = cfg.get("RELEASE_DIR", "/opt/agentstack/release")
    reg_addr = f"{node['ip']}:5000"
    user = cfg.get("REGISTRY_USER", "agentstack")
    password = cfg.get("REGISTRY_PASSWORD", "")
    if not password:
        print("需要 options.registry.config.REGISTRY_PASSWORD")
        return 1
    print(f"中央仓库: {reg_addr}（部署载荷 {release_dir}/images/）")
    rc, out, err = run(node, f"ls {release_dir}/images/*.tar 2>/dev/null | wc -l")
    n = int(out.strip() or 0)
    if not n:
        print(f"未找到镜像 tar（{release_dir}/images/）")
        return 1
    print(f"发现 {n} 个镜像 tar，开始 load + push（使用 --dry 可先预览）")
    cmd = (
        f"cd {release_dir}/images && for t in *.tar *.tar.gz; do"
        f" [ -e \"$t\" ] || continue; docker load -i \"$t\" || exit 1; done && "
        f"echo {shq(password)} | docker login {reg_addr} -u {user} --password-stdin && "
        f"docker images --format '{{{{.Repository}}}}:{{{{.Tag}}}}' | "
        f"grep -v 'registry$' | sort -u | while read img; do"
        f" repo=${{img%%:*}}; name=${{repo##*/}};"
        f" docker tag \"$img\" {reg_addr}/\"$name\" && docker push {reg_addr}/\"$name\" || exit 1; done"
    )
    rc, out, err = run(node, cmd, timeout=3600, dry=args.dry)
    tail = (out + err).strip().splitlines()[-15:]
    print("\n".join(tail))
    if rc == 0:
        print(f"\n镜像已全部推入 {reg_addr}（各工作节点 docker pull {reg_addr}/<name> 即取）")
    return rc


def load_conf():
    """凭据集中来源：/etc/agentstack/agentstack.conf 各组件段；inventory options.config 优先级更高"""
    import configparser
    p = "/etc/agentstack/agentstack.conf"
    if not os.path.exists(p):
        return {}
    cp = configparser.ConfigParser()
    cp.optionxform = str  # 保留键名大小写（契约 config_schema 用大写键）
    cp.read(p, encoding="utf-8")
    return {s: dict(cp[s]) for s in cp.sections()}


def shq(s):
    return "'" + s.replace("'", "'\\''") + "'"


if __name__ == "__main__":
    sys.exit(main())
