"""中央 registry 镜像拉取公共步骤（v3.3 离线化改造）

fresh 冷启动唯一镜像来源 = orch 节点的 registry:5000（REGISTRY_HOST）；
registry 内为无前缀 repo 名，映射规则 base = 原名去掉最后一个 '/' 前缀（${img##*/}）：
  docker.1ms.run/pgvector/pgvector:pg16 -> pgvector:pg16
  gcr.m.daocloud.io/cadvisor/cadvisor:v0.52.1 -> cadvisor:v0.52.1
步骤含：daemon.json 追加 insecure-registries（变更即重启 docker）→ login →
pull 内网名 → re-tag 回原名 → 逐镜像验证（防单图失败被流水线吞掉）。
未配置 REGISTRY_HOST 时整体跳过（现役纳管场景沿用节点本地镜像）。
"""
import base64
from engine.transport import shell_quote as shq


def _daemon_json_py(reg_host):
    # 值烘焙 python：daemon.json 追加 insecure-registries，零引号嵌套
    return (
        "import json, os\n"
        f"addr = {reg_host!r}\n"
        "p = '/etc/docker/daemon.json'\n"
        "d = json.load(open(p)) if os.path.exists(p) else {}\n"
        "d.setdefault('storage-driver', 'overlay2')\n"
        "ir = d.setdefault('insecure-registries', [])\n"
        "if addr not in ir:\n"
        "    ir.append(addr)\n"
        "    json.dump(d, open(p, 'w'), indent=2)\n"
        "    print('CHANGED')\n"
        "else:\n"
        "    print('OK')\n"
    )


def _pull_bash(reg_host, reg_user, reg_pass, imgs):
    """imgs: 显式镜像名列表（值烘焙进脚本）"""
    py_b64 = base64.b64encode(_daemon_json_py(reg_host).encode()).decode()
    img_list = " ".join(imgs)
    bash = f"""set -e
ST=$(echo {py_b64} | base64 -d | python3)
if [ "$ST" = "CHANGED" ]; then systemctl restart docker; sleep 4; docker start $(docker ps -aq) >/dev/null 2>&1 || true; fi
echo {shq(reg_pass)} | docker login {shq(reg_host)} -u {shq(reg_user)} --password-stdin >/dev/null
for img in {img_list}; do
  base="${{img##*/}}"
  if ! docker image inspect "$img" >/dev/null 2>&1; then
    docker pull "{reg_host}/$base" && docker tag "{reg_host}/$base" "$img"
  fi
done
for img in {img_list}; do
  docker image inspect "$img" >/dev/null 2>&1 || {{ echo "MISSING $img" >&2; exit 1; }}
done
echo IMAGES-OK
"""
    return base64.b64encode(bash.encode()).decode()


def images_step(ctx, imgs, images_ready_fn=None, timeout=1800):
    """返回一个 install 步骤 dict（拉取全部 imgs 到本节点）。
    imgs: 显式镜像名列表；images_ready_fn: 自定义 check（缺省逐镜像 inspect）"""
    reg_host = ctx.q("REGISTRY_HOST", "")
    reg_user = ctx.q("REGISTRY_USER", "agentstack")
    reg_pass = ctx.q("REGISTRY_PASSWORD", "")

    def default_ready(c):
        if not reg_host:
            return True
        missing = 0
        for img in imgs:
            rc, out, _ = c.run(f"docker image inspect {shq(img)} >/dev/null 2>&1 && echo ok || echo no")
            if out.strip() != "ok":
                missing += 1
        return missing == 0

    def pull(c):
        if not reg_host:
            return
        b64 = _pull_bash(reg_host, reg_user, reg_pass, imgs)
        rc, out, err = c.run(f"echo {b64} | base64 -d | bash", timeout=timeout)
        if rc != 0 or "IMAGES-OK" not in out:
            raise RuntimeError(f"中央 registry({reg_host}) 镜像拉取失败: {(err or out).strip()[:400]}")

    return {"id": "images", "desc": f"中央 registry({reg_host or '未配置'}) 拉取 {len(imgs)} 镜像并回填原名",
            "check": images_ready_fn or default_ready, "run": pull}
