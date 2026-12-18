"""步骤执行器：幂等 check→run→复查；destroy 逆序对称回退"""
import engine.components as compreg


class Ctx:
    """组件执行上下文：绑定节点、契约、通道与配置"""

    def __init__(self, node, contract, inv, ledger, dry=False, local_node=None):
        # node: 执行通道目标。None = 走本地（单机模式，或节点 IP == 本机 IP 被归一）
        # local_node: 归一前的原始节点记录。保留它是为了让组件仍知道「服务端/本机是谁」，
        #   否则 node=None 会让依赖节点 IP 的逻辑退化成 127.0.0.1（all-in-one 的 NFS 守卫会失效）。
        self.node = node
        self.local_node = local_node if local_node is not None else node
        self.contract = contract
        self.inv = inv
        self.ledger = ledger
        self.dry = dry
        from engine.transport import run, put_file
        self.run = lambda cmd, timeout=600: run(node, cmd, timeout, dry)
        self.put_file = lambda l, r: put_file(node, l, r, dry)
        self.cfg = {}

    def server_ip(self, default="127.0.0.1"):
        """服务端 IP：优先取归一前的节点记录，其次本机出口地址。"""
        for cand in (self.local_node, self.node):
            if isinstance(cand, dict) and cand.get("ip"):
                return cand["ip"]
        try:
            import socket
            sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sk.connect(("10.255.255.255", 1))
            ip = sk.getsockname()[0]
            sk.close()
            return ip
        except Exception:
            return default

    def q(self, key, default=None):
        for item in self.contract.get("config_schema", []):
            if item["key"] == key:
                return self.cfg.get(key, item.get("default", default))
        return self.cfg.get(key, default)


def _steps_of(name, kind, ctx):
    impl = compreg.get_impl(name)
    if impl is None:
        return None
    if kind == "install":
        return impl.steps(ctx)
    if kind == "destroy":
        return impl.destroy_steps(ctx)
    fn = getattr(impl, "reset_steps", None)  # v3.4-T2：L1 轻量重置（无 reset_steps 的组件跳过）
    return fn(ctx) if fn else None


def execute(inv, contracts, order, ledger, dry=False, only=None, kind="install", log=print, conf=None,
            exclude=None):
    """kind=install/reset 正序 / destroy 逆序。返回 0 或首个失败组件名。conf=agentstack.conf 凭据集中来源
    exclude=逗号分隔组件名（如 "portal"）：整体跳过（L2 保留门户在线用）"""
    seq = order if kind in ("install", "reset") else list(reversed(order))
    conf = conf or {}
    ex = set(x.strip() for x in (exclude or "").split(",") if x.strip())
    # v3.8：placement 一等公民——组件序展开为 组件@节点 序列（同组件多 placement 逐节点执行）
    place_seq = []
    for name in seq:
        for nd in (_placement_nodes(inv, name) or [None]):
            place_seq.append((name, nd))
    if kind not in ("install", "reset"):
        place_seq.reverse()
    for name, p_node in place_seq:
        node = _normalize_node(inv["nodes"].get(p_node) if p_node else None)
        key = name if p_node is None else "%s@%s" % (name, p_node)
        if only and only not in (name, key):
            continue
        if ex and (name in ex or key in ex):
            log(f"[skip] {key}: --exclude 指定跳过（保留在线/现状）")
            continue
        c = contracts[name]
        ctx = Ctx(node, c, inv, ledger, dry, local_node=inv["nodes"].get(p_node) if p_node else None)
        ctx.cfg = {**conf.get(name, {}), **((inv.get("options", {}).get(name) or {}).get("config", {}))}
        steps = _steps_of(name, kind, ctx)
        if steps is None:
            if kind == "reset":
                log(f"[skip] {name}: 无 reset_steps（数据面无关，原样保留）")
            else:
                log(f"[skip] {name}: 组件实现未接入（后续迭代），plan 中仅展示占位")
            continue
        prefix = "[dry] " if dry else ""
        log(f"{prefix}== {kind} {key} ==")
        for st in steps:
            # reset 语义：步骤强制执行（清数据不可跳过），check 仅作执行后复查
            if kind != "reset" and st["check"](ctx):
                log(f"  ok  {st['id']}: 已满足，跳过")
                continue
            if dry:
                log(f"  run {st['id']}: {st['desc']}")
                continue
            try:
                st["run"](ctx)
            except Exception as e:
                log(f"  FAIL {st['id']}: {e} —— {st['desc']}")
                return key
            if not st["check"](ctx):
                log(f"  FAIL {st['id']}: 执行后复查未通过 —— {st['desc']}")
                return name
            log(f"  run {st['id']}: 完成")
        if kind == "install":
            if dry:
                log("  healthcheck (dry，跳过真实探活)")
                continue
            ok, detail = compreg.healthcheck(name, ctx)
            if not ok:
                log(f"  FAIL healthcheck: {detail}")
                return name
            log(f"  healthcheck PASS {detail}")
            ledger.mark(key, node["name"] if node else "local",
                        c.get("version", "?"), [s["id"] for s in steps])
        elif kind == "reset":
            if not dry:
                ok, detail = compreg.healthcheck(name, ctx)
                if not ok:
                    log(f"  FAIL healthcheck: {detail}")
                    return name
                log(f"  healthcheck PASS {detail}")
        else:
            if not dry:
                ledger.remove(key)
                compreg.post_destroy(name, ctx)
        log(f"{prefix}== {key} {kind} 完成 ==")
    return 0


def _local_ips():
    """枚举本机 IP 集合：127.0.0.1 + 主机名解析 + 出口网卡地址。

    all-in-one 的四个角色节点共用本机 IP，必须能识别出来才能走本地通道。
    """
    import socket
    ips = {"127.0.0.1", "::1", "localhost"}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            ips.add(info[4][0])
    except Exception:
        pass
    # 逐个探测本机常见地址（不依赖外部命令，缺 route 时静默跳过）
    for cand in ("0.0.0.0",):
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))       # 不发包，仅为选路
        ips.add(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    return ips


def _normalize_node(node):
    """节点 IP 等于本机 IP 时降级为 None（本地执行通道）。

    all-in-one 单机部署的节点名是纯逻辑名，ssh 无法解析；
    节点与执行机同机时应直接本地执行，而不是绕 ssh。
    """
    if not node:
        return None
    ip = (node.get("ip") or "").strip()
    if not ip:
        return node
    if ip in _local_ips():
        return None
    return node

def _placement_nodes(inv, comp):
    """v3.8：组件的全部 placement 节点列表（placement 一等公民）"""
    return [p.get("node") for p in inv["placements"] if p["component"] == comp]


def _placement_node(inv, comp):
    for p in inv["placements"]:
        if p["component"] == comp:
            return p["node"]
    return None
