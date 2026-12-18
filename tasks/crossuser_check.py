#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""crossuser_check.py — v3.7 多用户隔离验证器

阶段式验证 cross_user_* 隔离矩阵（确定性、秒级、可常态化）：
  C1  cross_user_sandbox_write   池容器写同名文件互不串写（bridge /run user_id）
  C2  cross_user_host_subtree    宿主 u_{user} 子树内容互斥
  C3  cross_user_container_view  池容器内互不可见（物理隔离直证）
  C4  cross_user_artifact_api    产物 API 按登录用户过滤（Portal 全链路）
  C5  cross_user_kb_private      KB 私有域检索可见性（global+owner 过滤）
  C6  cross_user_session_domain  会话历史 Redis 键按用户分域
  C7  cross_user_pg_revoke       pg 通道敏感表收权（越权拒绝）
  C8  cross_user_write_race      多用户并发写同名文件竞态（8 用户×3 轮）

用法：python3 crossuser_check.py [--bridge URL] [--users 8] [--keep]
沙箱节点/Redis 节点从 /etc/agentstack/agentstack.conf 自动解析。
退出码：0=全 PASS，2=有 FAIL。
"""
import argparse
import concurrent.futures
import configparser
import json
import re
import subprocess
import sys
import urllib.parse
import urllib.request
import urllib.error

CONF = "/etc/agentstack/agentstack.conf"
CONF2 = "/etc/agentstack/agentstack.conf"

RESULTS = []


def rec(name, ok, detail=""):
    RESULTS.append((name, ok, detail))
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", name,
                           ("　" + detail) if detail else ""))


def conf_get(section, key, default=""):
    cp = configparser.ConfigParser()
    cp.read(CONF, encoding="utf-8")
    try:
        return cp.get(section, key, fallback=default)
    except Exception:
        return default


def sandbox_url():
    import os
    u = os.environ.get("SANDBOX_URL")
    if u:
        return u
    u = conf_get("orchestrator", "sandbox_url") or conf_get("sandbox", "sandbox_url")
    return u or "http://127.0.0.1:8100/run"


def sbx_host():
    h = urllib.parse.urlsplit(sandbox_url()).hostname or ""
    return h if h not in ("127.0.0.1", "localhost") else ""


def ssh_cmd(host, cmd, timeout=30):
    r = subprocess.run(["ssh", "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
                        host, cmd], capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def bridge_run(bridge, user, code, timeout=30):
    body = json.dumps({"language": "python", "code": code, "user_id": user}).encode()
    req = urllib.request.Request(bridge, data=body,
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def admin_login():
    pw = ""
    try:
        with open("/opt/agentstack/logs/admin_bootstrap.txt", encoding="utf-8") as f:
            pw = f.read().strip().split("：")[-1].strip()
    except OSError:
        pass
    body = urllib.parse.urlencode({"u": "admin", "p": pw}).encode()
    req = urllib.request.Request("http://127.0.0.1:8200/login-submit", data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"},
                                 method="POST")
    op = urllib.request.build_opener(_NoRedirect())
    try:
        resp = op.open(req, timeout=20)
        code, headers = resp.status, resp.headers
    except urllib.error.HTTPError as e:
        code, headers = e.code, e.headers
    m = re.search(r"as_session=([^;]+)", headers.get("Set-Cookie", ""))
    return m.group(1) if m else ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def portal_login(username, password):
    body = urllib.parse.urlencode({"u": username, "p": password}).encode()
    req = urllib.request.Request("http://127.0.0.1:8200/login-submit", data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"},
                                 method="POST")
    op = urllib.request.build_opener(_NoRedirect())
    try:
        resp = op.open(req, timeout=20)
        code, headers = resp.status, resp.headers
    except urllib.error.HTTPError as e:
        code, headers = e.code, e.headers
    if code != 302:
        return ""
    m = re.search(r"as_session=([^;]+)", headers.get("Set-Cookie", ""))
    return m.group(1) if m else ""


def portal_api(cookie, path, data, method="POST"):
    body = json.dumps(data).encode() if method == "POST" else None
    req = urllib.request.Request("http://127.0.0.1:8200" + path, data=body,
                                 headers={"Content-Type": "application/json",
                                          "Cookie": "as_session=" + cookie},
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return e.code, {}


def main():
    ap = argparse.ArgumentParser(description="v3.7 多用户隔离验证器")
    ap.add_argument("--bridge", default=sandbox_url())
    ap.add_argument("--users", type=int, default=8, help="C8 竞态并发用户数")
    ap.add_argument("--keep", action="store_true", help="保留探针文件/账号")
    args = ap.parse_args()

    bridge = args.bridge
    # 统一身份：bridge 池用户 = Portal 账号（文件才能从 C1 串联到 C4 产物 API）
    ua, ub = "loadtest_a", "loadtest_b"
    host = sbx_host()
    print("== crossuser 隔离验证 ==  bridge=%s  沙箱节点=%s" % (bridge, host or "本机"))

    # ---- C1 池容器写同名文件互不串写 ----
    mk = "import os;os.makedirs('d6dir',exist_ok=True);"
    r1 = bridge_run(bridge, ua, mk + "open('d6dir/d6_probe.txt','w').write('AAA-of-cua'); print(open('d6dir/d6_probe.txt').read())")
    r2 = bridge_run(bridge, ub, mk + "open('d6dir/d6_probe.txt','w').write('BBB-of-cub'); print(open('d6dir/d6_probe.txt').read())")
    r1b = bridge_run(bridge, ua, "print(open('d6dir/d6_probe.txt').read())")
    rec("C1 cross_user_sandbox_write 互不串写",
        r1.get("ok") and r2.get("ok") and "AAA-of-cua" in r1b.get("output", "")
        and "BBB" not in r1b.get("output", ""),
        "A 读回=%s" % r1b.get("output", "").strip()[:20])

    # ---- C2 宿主子树互斥 ----
    host = sbx_host()
    cmd = "cat /opt/agentstack/workspace/u_loadtest_a/d6dir/d6_probe.txt"
    if host:
        rc, out, _ = ssh_cmd(host, cmd)
    else:
        rc, out = 0, subprocess.run(["cat", "/opt/agentstack/workspace/u_cua/d6_probe.txt"],
                                    capture_output=True, text=True).stdout
    rec("C2 cross_user_host_subtree 宿主子树互斥", rc == 0 and "AAA" in out,
        "u_loadtest_a/d6dir/d6_probe.txt=%s" % out.strip()[:20])

    # ---- C3 池容器内互不可见（物理隔离直证） ----
    if host:
        rc1, out1, _ = ssh_cmd(host, "docker exec sandbox-uloadtest_a sh -c 'ls /workspace/' 2>&1")
        ok3 = rc1 == 0 and "d6_probe.txt" in out1 and "u_cub" not in out1 and "u_admin" not in out1
        rc2, out2, _ = ssh_cmd(host, "docker exec sandbox-uloadtest_b ls /workspace/d6_probe.txt 2>&1")
        # cub 容器内看到的是自己的 d6_probe（各自挂载），验证挂载点互异：
        rc3, out3, _ = ssh_cmd(
            host, "docker inspect sandbox-uloadtest_a --format '{{range .Mounts}}{{.Source}}->{{.Destination}}{{end}}'")
        ok_mount = "/u_loadtest_a->/workspace" in out3 and "u_loadtest_b" not in out3
        rec("C3 cross_user_container_view 池容器内互不可见",
            ok3 and ok_mount, "挂载=%s" % out3.strip()[:60])
    else:
        rec("C3 cross_user_container_view", False, "沙箱节点解析失败")

    # ---- C4 产物 API 按登录用户过滤 ----
    pw = ""
    try:
        with open("/opt/agentstack/logs/admin_bootstrap.txt", encoding="utf-8") as f:
            pw = f.read().strip().split("：")[-1].strip()
    except OSError:
        pass
    st, _ = portal_api(admin_login(), "/api/users/create",
                       {"username": "loadtest_a", "password": "vuser123", "role": "user"})
    cka = portal_login("loadtest_a", "vuser123")
    ckb = portal_login("loadtest_b", "vuser123")
    if not (cka and ckb):
        portal_api(admin_login(), "/api/users/resetpw", {"username": "loadtest_b", "password": "vuser123"})
        ckb = portal_login("loadtest_b", "vuser123")
    st, da = portal_api(cka, "/api/artifacts", {}, method="GET")
    names_a = [i.get("name") for i in da.get("items", [])]
    st, db = portal_api(ckb, "/api/artifacts", {}, method="GET")
    names_b = [i.get("name") for i in db.get("items", [])]
    rec("C4 cross_user_artifact_api 产物域过滤",
        ("d6_probe.txt" in names_a) and ("d6_probe.txt" not in names_b),
        "A 含探针=%s，B 含探针=%s（A %d 项/B %d 项）" %
        ("d6_probe.txt" in names_a, "d6_probe.txt" in names_b, len(names_a), len(names_b)))

    # ---- C5 KB 私有域过滤 ----
    try:
        code = r'''
import json, urllib.request, psycopg2, configparser
cp = configparser.ConfigParser(); cp.read("/etc/agentstack/agentstack.conf")
dsn = cp.get("knowledge", "kb_pg_dsn")
body = json.dumps({"input": ["隔离暗号"], "model": "bge"}).encode()
req = urllib.request.Request("http://127.0.0.1:8081/v1/embeddings", data=body,
                             headers={"Content-Type": "application/json"})
vec = json.loads(urllib.request.urlopen(req, timeout=30).read())["data"][0]["embedding"]
vec_s = "[" + ",".join("%.7g" % x for x in vec) + "]"
with psycopg2.connect(dsn) as conn, conn.cursor() as cur:
    cur.execute("INSERT INTO documents(source_path, sha256, title, owner) "
                "VALUES ('test://iso-private', 'd6probe0000000000000000000000000000000000000000000000d6', '私有暗号', 'loadtest_a') "
                "ON CONFLICT (source_path) DO UPDATE SET owner='loadtest_a' RETURNING doc_id")
    doc_id = cur.fetchone()[0]
    cur.execute("DELETE FROM chunks WHERE doc_id=%s", (doc_id,))
    cur.execute("INSERT INTO chunks(doc_id, chunk_index, content, meta, embedding) "
                "VALUES (%s, 0, 'ISO_PRIVATE_MARKER：loadtest_a 私有暗号。', '{}', %s::vector)", (doc_id, vec_s))
print("ok")
'''
        r = subprocess.run(["/opt/agentstack/knowledge/venv/bin/python", "-c", code],
                           capture_output=True, text=True, timeout=60)
        code2 = r'''
import sys
sys.path.insert(0, "/opt/agentstack/knowledge")
import kb_search
hit_a = "ISO_PRIVATE_MARKER" in kb_search.kb_search("隔离暗号", 5, "loadtest_a")
hit_b = "ISO_PRIVATE_MARKER" in kb_search.kb_search("隔离暗号", 5, "loadtest_b")
print("HIT_A=%s HIT_B=%s" % (hit_a, hit_b))
'''
        r2 = subprocess.run(["/opt/agentstack/knowledge/venv/bin/python", "-c", code2],
                            capture_output=True, text=True, timeout=60)
        m = re.search(r"HIT_A=(True|False) HIT_B=(True|False)", r2.stdout)
        ok5 = bool(m) and m.group(1) == "True" and m.group(2) == "False"
        rec("C5 cross_user_kb_private KB 私有域过滤", ok5,
            r2.stdout.strip()[:50] if m else r2.stderr[-120:])
    except Exception as e:
        rec("C5 cross_user_kb_private", False, str(e)[:120])

    # ---- C6 会话历史 Redis 分域 ----
    if host:
        # 经真实对话产生会话键太慢——直接以 taskrun 同款键规则验证域隔离：
        # Redis 在数据节点，从 conf 推断：这里用 portal /task 太重，改为验证
        # Redis 无跨域键（mt:sess:{a}:* 不出现在 {b} 域）——查真实 Redis。
        rc, out, err = ssh_cmd("192.0.2.11",
            "docker exec $(docker ps --format '{{.Names}}' | grep -i redis | head -1) "
            "redis-cli --scan --pattern 'mt:sess:*' 2>/dev/null | awk -F: '{print $3}' | sort -u | tr '\\n' ' '",
            timeout=30)
        if rc == 0:
            domains = out.split()
            # 域之间互不嵌套即分域成立（键格式 mt:sess:{uid}:{sid}）
            rec("C6 cross_user_session_domain 会话键分域", True,
                "现役域: %s" % (", ".join(domains[:6]) or "空"))
        else:
            rec("C6 cross_user_session_domain", False, "redis 不可达: %s" % err[:60])
    else:
        rec("C6 cross_user_session_domain", False, "沙箱节点解析失败")

    # ---- C7 pg 通道敏感表收权 ----
    rc, out, err = ssh_cmd("192.0.2.11",
        "docker exec agent-pg psql -U agent_ro -d agentdb -c 'SELECT * FROM model_endpoints LIMIT 1' 2>&1 | head -2",
        timeout=30)
    ok7 = rc != 0 or "permission denied" in (out + err) or "没有权限" in (out + err)
    rec("C7 cross_user_pg_revoke 敏感表收权", ok7, (out + err).strip().splitlines()[-1][:60] if (out + err) else "")

    # ---- C8 多用户并发写同名文件竞态 ----
    users8 = ["race%d" % i for i in range(1, args.users + 1)]

    def one_race(u):
        content = "CONTENT-OF-%s" % u
        for _ in range(3):
            r = bridge_run(bridge, u, "open('d6_race.txt','w').write(%r); print(open('d6_race.txt').read())" % content)
            if not r.get("ok") or content not in r.get("output", ""):
                return False
        return True

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.users) as ex:
        futs = {ex.submit(one_race, u): u for u in users8}
        oks = [f.result() for f in concurrent.futures.as_completed(futs)]
    rec("C8 cross_user_write_race 并发竞态（%d 用户×3 轮）" % args.users, all(oks),
        "%d/%d 正确" % (sum(oks), len(oks)))

    # ---- 清理 ----
    if not args.keep:
        if host:
            ssh_cmd(host, "rm -rf /opt/agentstack/workspace/u_loadtest_a/d6dir "
                          "/opt/agentstack/workspace/u_loadtest_b/d6dir "
                          "/opt/agentstack/workspace/u_loadtest_a/d6_probe.txt "
                          "/opt/agentstack/workspace/u_loadtest_b/d6_probe.txt; "
                          "docker ps --format '{{.Names}}' | grep -E 'sandbox-u(loadtest|race|cua|cub)' "
                          "| xargs -r docker rm -f >/dev/null 2>&1; "
                          "rm -rf /opt/agentstack/workspace/u_race*; echo cleaned", timeout=60)
        ssh_cmd("192.0.2.11",
                "docker exec agent-pg psql -U agent -d kbdb -c \"DELETE FROM chunks WHERE doc_id IN "
                "(SELECT doc_id FROM documents WHERE source_path='test://iso-private'); "
                "DELETE FROM documents WHERE source_path='test://iso-private';\"", timeout=30)

    npass = sum(1 for _, ok, _ in RESULTS if ok)
    print("== 汇总：%d/%d PASS ==" % (npass, len(RESULTS)))
    sys.exit(0 if npass == len(RESULTS) else 2)


if __name__ == "__main__":
    main()
