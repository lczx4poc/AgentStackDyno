"""inventory 加载与轻量校验（深度校验复用 contract_check.py）"""
import os
import yaml


def load(path):
    with open(path, encoding="utf-8") as f:
        d = yaml.safe_load(f)
    if d.get("apiVersion") != "inventory/v1":
        raise SystemExit(f"[inv] apiVersion 必须为 inventory/v1: {path}")
    nodes = {}
    for n in d.get("nodes", []):
        nodes[n["name"]] = {
            "name": n["name"],
            "ip": n["ip"],
            "role": n.get("role", "worker"),
            "labels": n.get("labels", []),
            "user": n.get("user", "root"),
        }
    placements = []
    for p in d.get("placements", []):
        placements.append({
            "component": p["component"],
            "node": p["node"],
            "instance": int(p.get("instance", 1)),
            "note": p.get("note", ""),
        })
    inv = {
        "name": d.get("name", os.path.splitext(os.path.basename(path))[0]),
        "nodes": nodes,
        "placements": placements,
        "options": d.get("options", {}),
    }
    # 单机形态判定：仅一个节点时本地通道直连（同一入口的两种形态）
    inv["standalone"] = len(nodes) == 1
    return inv


def node_of(inv, comp_name, instance=1):
    for p in inv["placements"]:
        if p["component"] == comp_name and p["instance"] == instance:
            return inv["nodes"][p["node"]]
    return None


def nodes_of(inv, comp_name):
    return [inv["nodes"][p["node"]] for p in inv["placements"] if p["component"] == comp_name]
