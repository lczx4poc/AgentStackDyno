"""状态台账：引擎装了什么、装在哪、何时装的——destroy 与幂等的依据"""
import json
import os
import shutil
import time


class Ledger:
    def __init__(self, path):
        self.path = path
        self.data = {"version": 1, "components": {}}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        self._migrate()

    def _migrate(self):
        """v3.8：旧键（纯组件名）→ 组件@节点（节点取记录内 node 字段），留 .bak"""
        comps = self.data.get("components") or {}
        old = {k: v for k, v in comps.items() if "@" not in k}
        if not old:
            return
        try:
            shutil.copy2(self.path, self.path + ".bak_v38d1")
        except Exception:
            pass
        for k, v in old.items():
            nd = (v or {}).get("node") or "local"
            comps["%s@%s" % (k, nd)] = v
            del comps[k]
        self.save()

    def get(self, comp):
        return self.data["components"].get(comp)

    def mark(self, comp, node_name, contract_version, steps_done, extra=None):
        self.data["components"][comp] = {
            "node": node_name,
            "contract_version": contract_version,
            "steps_done": steps_done,
            "installed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "extra": extra or {},
        }
        self.save()

    def remove(self, comp):
        self.data["components"].pop(comp, None)
        self.save()

    def save(self):
        d = os.path.dirname(os.path.abspath(self.path))
        if d:
            os.makedirs(d, exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
