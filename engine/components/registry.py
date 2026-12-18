"""registry 组件：docker-registry 宿主包纳管（host-package 首例）

安装步骤（幂等）：
  1. 包就绪（部署载荷 debs 离线安装 docker-registry + python3-bcrypt 依赖链）
  2. 配置文件写入（storage/auth/http）
  3. htpasswd 鉴权文件（python3-bcrypt 生成；registry 只接受 bcrypt，apr1 无效）
  4. systemd enable --now
健康检查：本机 /v2/ 带 Basic Auth 返回 200
destroy：停用服务（数据保留，销毁数据须显式二次确认）
"""
import shlex
from engine.transport import shell_quote as shq


def steps(ctx):
    root = ctx.q("REGISTRY_STORAGE_ROOT", "/var/lib/docker-registry")
    user = ctx.q("REGISTRY_USER", "agentstack")
    password = ctx.q("REGISTRY_PASSWORD", "")

    def pkg_ready(c):
        # 包就绪 = docker-registry 已装 + bcrypt 可导入。后者是 htpasswd 生成的硬依赖，
        # v4.35 起纳入本步骤（裸系统上 python3-bcrypt / -cffi-backend / -six 并非默认安装，
        # 缺了会在 auth 步骤报“需要节点安装 python3-bcrypt”，此前靠现场 apt 补，属外网依赖破口）。
        rc, out, _ = c.run("dpkg -s docker-registry 2>/dev/null | grep -c '^Status: install ok'; "
                           "python3 -c 'import bcrypt' 2>/dev/null && echo BCRYPT-OK || echo BCRYPT-MISS")
        lines = [x.strip() for x in out.strip().splitlines()]
        return len(lines) >= 2 and lines[0] == "1" and lines[-1] == "BCRYPT-OK"

    def install_pkg(c):
        # 离线优先：部署载荷 debs；失败再回退 apt（在线环境）
        r = ctx.q("RELEASE_DIR", "/opt/agentstack/release")
        rc, out, err = c.run("dpkg -s docker-registry >/dev/null 2>&1 || "
                             f"dpkg -i {shlex.quote(r)}/debs/docker-registry*.deb || apt-get install -y docker-registry")
        if rc != 0:
            return rc
        # bcrypt 及其 python3 依赖（cffi-backend / six / libffi8）：裸系统缺省未装，
        # 部署载荷 debs 内离线补齐；缺包时给出可执行的现场指令而不是让 auth 步骤神秘失败。
        rc2, out2, err2 = c.run(
            "python3 -c 'import bcrypt' 2>/dev/null && echo ALREADY || ("
            f"dpkg -i {shlex.quote(r)}/debs/python3-bcrypt*.deb "
            f"{shlex.quote(r)}/debs/python3-cffi-backend*.deb "
            f"{shlex.quote(r)}/debs/python3-six*.deb "
            f"{shlex.quote(r)}/debs/libffi8*.deb 2>/dev/null || true); "
            "python3 -c 'import bcrypt' 2>/dev/null && echo INSTALLED || echo MISSING")
        if "MISSING" in (out2 or ""):
            raise RuntimeError("[registry] 节点缺 python3-bcrypt 且部署载荷 debs 内无可安装包："
                               "请把 python3-bcrypt/python3-cffi-backend/python3-six/libffi8 的 deb "
                               "放进 release/debs，或现场 apt install python3-bcrypt")
        return rc2

    release = ctx.q("RELEASE_DIR", "/opt/agentstack/release")

    def seed_ready(c):
        # 部署载荷携带 images-registry.tgz（registry 存储快照）时：存储已有 blob 即视为已种子；
        # 无该离线包（在线/无镜像发行形态）时本步骤直接跳过
        rc, out, _ = c.run(
            f"test -f {shq(release)}/images-registry.tgz || echo NOPKG; "
            f"ls {shq(root)}/docker/registry/v2/blobs/sha256 2>/dev/null | head -1")
        lines = out.strip().splitlines()
        if lines and lines[0].strip() == "NOPKG":
            return True
        return bool(lines) and lines[-1].strip() not in ("", "0")

    def seed_images(c):
        # registry 存储快照解压即入库（blob 格式可移植）；服务未启动前操作，无一致性风险
        rc, out, err = c.run(f"mkdir -p /var/lib && tar xf {shq(release)}/images-registry.tgz -C /var/lib && "
                             f"ls {shq(root)}/docker/registry/v2/blobs/sha256 | head -1", timeout=600)
        if rc != 0:
            raise RuntimeError(f"镜像存储种子解压失败: {(err or out).strip()[:300]}")

    def cfg_ready(c):
        # 配置须同时满足：存储根正确 + htpasswd 路径正确（现役实例 path 指向目录的坏配置须修正）
        rc, out, _ = c.run(
            f"grep -c 'rootdirectory: {root}' /etc/docker/registry/config.yml; "
            "grep -c 'path: /etc/docker/registry/htpasswd' /etc/docker/registry/config.yml")
        lines = out.strip().splitlines()
        return len(lines) == 2 and lines[0].strip() == "1" and lines[1].strip() == "1"

    def write_cfg(c):
        cfg = (
            "version: 0.1\n"
            "log:\n  fields:\n    service: registry\n"
            "storage:\n  cache:\n    blobdescriptor: inmemory\n"
            f"  filesystem:\n    rootdirectory: {root}\n"
            "  delete:\n    enabled: true\n"
            "http:\n  addr: :5000\n  headers:\n"
            "    X-Content-Type-Options: [nosniff]\n"
            "auth:\n  htpasswd:\n    realm: basic-realm\n"
            "    path: /etc/docker/registry/htpasswd\n"
            "health:\n  storagedriver:\n    enabled: true\n    interval: 10s\n    threshold: 3\n"
        )
        c.run(f"mkdir -p /etc/docker/registry {root}")
        local = "/tmp/registry.config.yml"
        with open(local, "w", encoding="utf-8") as f:
            f.write(cfg)
        c.put_file(local, "/etc/docker/registry/config.yml")
        c.run("systemctl restart docker-registry 2>/dev/null; true")

    def auth_ready(c):
        # 防旧部署残留：htpasswd 存在（bcrypt）且当前 conf 密码实测可通过 Basic Auth；
        # 旧实例的旧密码文件也能通过格式检查，必须用凭证实测才能识别漂移。
        rc, out, _ = c.run("grep -cE ':\\$2[aby]\\$' /etc/docker/registry/htpasswd 2>/dev/null")
        if out.strip() != "1":
            return False
        if not password:
            return True  # 未配置凭证的现役纳管场景：降级为仅格式校验
        # v4.35：restart 后首次请求可能撞上鉴权后端未就绪（实测返回 401 →
        # 复查判 FAIL、安装中断）。改为最多 20s 轮询，任一时刻 200 即视为就绪。
        cred = shlex.quote("%s:%s" % (user, password))
        rc, out, _ = c.run(
            "for i in $(seq 1 20); do code=$(curl -s -o /dev/null -w '%{http_code}' "
            f"-u {cred} http://127.0.0.1:5000/v2/ 2>/dev/null || echo 000); "
            "[ \"$code\" = \"200\" ] && echo 200 && break; echo \"$code\"; sleep 1; done")
        codes = [x.strip() for x in (out or "").strip().splitlines() if x.strip()]
        return bool(codes) and codes[-1] == "200"

    def write_auth(c):
        if not password:
            raise RuntimeError("[registry] 需要配置 REGISTRY_PASSWORD（options.registry.config）")
        # registry htpasswd 仅支持 bcrypt（apr1 不被接受）；用节点 python3-bcrypt 在远端生成
        import base64
        pw_b64 = base64.b64encode(password.encode()).decode()
        cmd = (
            "PW=$(echo " + shq(pw_b64) + " | base64 -d); "
            "python3 -c \"import bcrypt,sys;"
            "sys.stdout.write('\"$REG_USER\"'+':'+bcrypt.hashpw(sys.argv[1].encode(), bcrypt.gensalt()).decode()+chr(10))\" "
            "\"$PW\" > /etc/docker/registry/htpasswd || "
            "echo '需要节点安装 python3-bcrypt（apt install python3-bcrypt）' >&2"
        )
        c.run(f"REG_USER={shq(user)}; {cmd}")
        c.run("chmod 644 /etc/docker/registry/htpasswd")
        c.run("systemctl restart docker-registry 2>/dev/null; true")
        # v3.8：就绪等待；v4.35 改为等"带凭证 200"（此前只等非 000，
        # restart 窗口内拿到 401 就让后续复查误判失败）
        c.run("for i in $(seq 1 30); do code=$(curl -s -o /dev/null -w '%{http_code}' "
              f"-u {shlex.quote('%s:%s' % (user, password))} http://127.0.0.1:5000/v2/ 2>/dev/null || echo 000); "
              "[ \"$code\" = \"200\" ] && break; sleep 1; done; true")

    def svc_ready(c):
        rc, out, _ = c.run("systemctl is-active docker-registry")
        return out.strip() == "active"

    def start_svc(c):
        c.run("systemctl daemon-reload; systemctl enable --now docker-registry")

    # docker 客户端声明 insecure-registries（本节点地址），否则 push/pull 默认走 HTTPS 失败
    addr = f"{ctx.node['ip']}:5000" if ctx.node else "127.0.0.1:5000"

    def dc_ready(c):
        rc, out, _ = c.run(f"docker info 2>/dev/null | grep -cF {shq(addr)}")
        return out.strip() not in ("", "0")

    def write_dc(c):
        import base64
        script = (
            "import json, os\n"
            f"addr = {addr!r}\n"
            "p = '/etc/docker/daemon.json'\n"
            "d = json.load(open(p)) if os.path.exists(p) else {}\n"
            "d.setdefault('storage-driver', 'overlay2')\n"
            "ir = d.setdefault('insecure-registries', [])\n"
            "if addr not in ir:\n    ir.append(addr)\n"
            "json.dump(d, open(p, 'w'), indent=2)\n"
            "print('daemon.json updated:', d)\n"
        )
        b64 = base64.b64encode(script.encode()).decode()
        rc, out, err = c.run(f"echo {b64} | base64 -d | python3 && systemctl restart docker && sleep 3")
        if rc != 0:
            raise RuntimeError(f"daemon.json 写入/重启失败: {err.strip()[:200]}")

    return [
        {"id": "pkg", "desc": "docker-registry 宿主包离线安装", "check": pkg_ready, "run": install_pkg},
        {"id": "seed-images", "desc": "离线镜像存储种子（images-registry.tgz 解压入库）", "check": seed_ready, "run": seed_images},
        {"id": "config", "desc": "写入 /etc/docker/registry/config.yml", "check": cfg_ready, "run": write_cfg},
        {"id": "auth", "desc": "生成 htpasswd 鉴权文件（bcrypt）", "check": auth_ready, "run": write_auth},
        {"id": "docker-client", "desc": f"daemon.json 声明 insecure-registries {addr} 并重启 docker", "check": dc_ready, "run": write_dc},
        {"id": "service", "desc": "systemd enable --now docker-registry", "check": svc_ready, "run": start_svc},
    ]


def healthcheck(ctx):
    user = ctx.q("REGISTRY_USER", "agentstack")
    password = ctx.q("REGISTRY_PASSWORD", "")
    if not password:
        # 纳管现役实例场景：未配置凭证时降级为 服务active + 端口监听 探活
        rc, out, _ = ctx.run("systemctl is-active docker-registry; ss -tln | grep -c ':5000 '")
        lines = out.strip().splitlines()
        ok = len(lines) >= 2 and lines[0].strip() == "active" and lines[1].strip() not in ("", "0")
        return (ok, "降级探活：service active + :5000 listening" if ok else f"降级探活失败: {out.strip()}")
    rc, out, err = ctx.run(
        f"curl -s -o /dev/null -w '%{{http_code}}' -u {shlex.quote(user)}:{shlex.quote(password)} http://127.0.0.1:5000/v2/")
    if out.strip() == "200":
        return True, "/v2/ 200"
    return False, f"/v2/ 返回 {out.strip() or err.strip()}"


def destroy_steps(ctx):
    def stopped(c):
        rc, out, _ = c.run("systemctl is-active docker-registry")
        return out.strip() != "active"

    def stop(c):
        c.run("systemctl disable --now docker-registry")

    return [{"id": "service-off", "desc": "停用并禁用 docker-registry（镜像数据保留）",
             "check": stopped, "run": stop}]


def post_destroy(ctx):
    # 数据保留原则：/var/lib/docker-registry 不动；销毁数据需人工显式执行（向导二次确认）
    pass
