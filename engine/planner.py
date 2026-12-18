"""依赖拓扑排序：从契约目录生成安装顺序（确定性输出）"""
import os
import yaml


def load_contracts(contracts_dir):
    contracts = {}
    for fn in sorted(os.listdir(contracts_dir)):
        if not fn.endswith(".yaml"):
            continue
        with open(os.path.join(contracts_dir, fn), encoding="utf-8") as f:
            c = yaml.safe_load(f)
        contracts[c["name"]] = c
    return contracts


def topo_order(contracts, inv, verbose=True):
    """仅对 inventory 中已放置的组件排序；depends 指向未放置组件时报错（必装）或降级（可选）。"""
    placed = {p["component"] for p in inv["placements"]}
    deps = {}
    for name in placed:
        c = contracts.get(name)
        if c is None:
            raise SystemExit(f"[plan] 契约缺失: {name}")
        hard, soft = [], []
        for d in c.get("depends", []) or []:
            (soft if contracts.get(d, {}).get("optional") else hard).append(d)
        hard += soft  # soft 依赖也参与排序，但缺失不报错
        for d in hard:
            if d not in placed:
                if d in (c.get("soft_depends") or []) or contracts.get(d, {}).get("optional"):
                    if verbose:
                        print(f"[plan] 跳过可选依赖（未部署）: {name} -> {d}")
                    continue
                raise SystemExit(f"[plan] 必装依赖未部署: {name} -> {d}")
        deps[name] = [d for d in hard if d in placed]
    # Kahn，同层按名字排序保证确定性
    order, done = [], set()
    remaining = set(placed)
    while remaining:
        ready = sorted(n for n in remaining if all(d in done for d in deps.get(n, [])))
        if not ready:
            raise SystemExit(f"[plan] 依赖环: {sorted(remaining)}")
        for n in ready:
            order.append(n)
            done.add(n)
            remaining.discard(n)
    return order
