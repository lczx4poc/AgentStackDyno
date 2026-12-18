#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AgentStackDyno 开源部署向导（:8300）

基于源码仓的图形化部署向导：环境三态判别 → 参数收集 → 调用 prepare_components.sh
全量装配（核心服务/沙箱/观测栈/压测台） → 实时日志 → 自检与凭据交付。
仅用 Python3 标准库，零第三方依赖；与 Portal「部署与运维」页外跳入口（/api/wiz 徽标）对接。

用法：python3 wizard.py  （建议 systemd 常驻：deploy/systemd/agent-wizard.service）
"""
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO = os.path.dirname(os.path.abspath(__file__))
PREPARE = os.path.join(REPO, "prepare_components.sh")
LOG_PATH = "/tmp/agentstack_wizard_install.log"
PORT = int(os.environ.get("WIZARD_PORT", "8300"))

STATE = {"pid": None, "proc": None, "started": 0.0, "returncode": None}
_LOCK = threading.Lock()

# ---------------- 环境判别 ----------------

def _version():
    try:
        with open(os.path.join(REPO, "release", "VERSION"), encoding="utf-8") as f:
            return f.read().strip() or "dev"
    except Exception:
        return "dev"


def _svc_active(name):
    try:
        r = subprocess.run(["systemctl", "is-active", name],
                           capture_output=True, text=True, timeout=5)
        return r.stdout.strip() == "active"
    except Exception:
        return False


def _core_state():
    names = ["agent-litellm", "agent-orchestrator", "agent-portal"]
    return {n: _svc_active(n) for n in names}


def tier():
    """fresh：未落位；deployed：核心服务全活；partial：其余一切残留态。"""
    installed = os.path.exists("/opt/agentstack/portal/portal_server.py")
    st = _core_state()
    if not installed:
        return "fresh"
    if all(st.values()):
        return "deployed"
    return "partial"


def _port_open(port, host="127.0.0.1", t=1.0):
    try:
        with socket.create_connection((host, port), timeout=t):
            return True
    except Exception:
        return False


# ---------------- 安装执行 ----------------

def running():
    p = STATE.get("proc")
    return bool(p and p.poll() is None)


def start_install(form):
    with _LOCK:
        if running():
            return False, "已有安装任务在执行（pid %s）" % STATE["pid"]
        env = dict(os.environ)
        env.update({
            "PG_PASSWORD": form.get("pg_password", ""),
            "OPENAI_BASE": form.get("openai_base", ""),
            "OPENAI_MODEL": form.get("openai_model", ""),
            "OPENAI_KEY": form.get("openai_key") or "dummy",
            "PIP_INDEX": form.get("pip_index") or "https://mirrors.aliyun.com/pypi/simple/",
            "DOCKER_MIRROR": form.get("docker_mirror") or "docker.1ms.run",
            "WITH_OBS": "1" if form.get("with_obs") else "0",
            "WITH_MOCK": "1" if form.get("with_mock") else "0",
            "WITH_LOCUST": "1" if form.get("with_locust") else "0",
            "WITH_SBX_IMAGE": "1" if form.get("with_sbx_image") else "0",
        })
        if form.get("install_dir"):
            env["INSTALL_DIR"] = form["install_dir"]
        for k in ("PG_PASSWORD",):
            if not env[k]:
                return False, "缺少必填参数 PG_PASSWORD"
        if not env["OPENAI_BASE"] or not env["OPENAI_MODEL"]:
            return False, "缺少必填参数 OPENAI_BASE / OPENAI_MODEL"
        logf = open(LOG_PATH, "w")
        proc = subprocess.Popen(["bash", PREPARE], stdout=logf, stderr=subprocess.STDOUT,
                                env=env, start_new_session=True, cwd=REPO)
        STATE.update({"pid": proc.pid, "proc": proc, "started": time.time(),
                      "returncode": None})
        return True, proc.pid


def log_tail(n=250):
    try:
        with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        return lines[-n:]
    except Exception:
        return []


CRED_PATTERNS = [
    ("MASTER_KEY", r"MASTER_KEY : (sk-\S+)"),
    ("litellm UI", r"litellm UI 登录\s+: admin / (\S+)"),
    ("Grafana 管理员", r"Grafana 管理员\s+: admin / (\S+)"),
    ("Langfuse 登录", r"Langfuse 登录\s+: (\S+ / \S+)"),
]


def creds():
    out = {}
    try:
        with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
            txt = f.read()
        for k, pat in CRED_PATTERNS:
            m = re.search(pat, txt)
            if m:
                out[k] = m.group(1)
    except Exception:
        pass
    boot = "/opt/agentstack/logs/admin_bootstrap.txt"
    if os.path.exists(boot):
        try:
            with open(boot, encoding="utf-8") as f:
                m = re.search(r"修改）：(\S+)", f.read())
            if m:
                out["Portal 管理员"] = "admin / " + m.group(1)
        except Exception:
            pass
    return out


def verify():
    services = {n: _svc_active(n) for n in
                ["agent-litellm", "agent-orchestrator", "agent-portal", "agent-embedding",
                 "agent-sandbox", "agent-mock", "agent-locust"]}
    ports = {p: _port_open(p) for p in
             [4000, 8000, 8200, 8081, 8100, 9301, 8089, 9090, 3300, 3000]}
    obs_containers = []
    try:
        r = subprocess.run(["docker", "ps", "--format", "{{.Names}}"],
                           capture_output=True, text=True, timeout=8)
        names = set(r.stdout.split())
        obs_containers = sorted(n for n in names if
                                n in ("prometheus", "grafana", "langfuse-web",
                                      "langfuse-worker", "clickhouse", "minio") or
                                n.startswith("langfuse"))
    except Exception:
        pass
    return {"tier": tier(), "services": services, "ports": ports,
            "obs_containers": obs_containers, "creds": creds(),
            "install_running": running(),
            "returncode": STATE.get("returncode")}


# ---------------- 页面 ----------------

PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AgentStackDyno 部署向导</title>
<style>
*{box-sizing:border-box}body{font-family:"Microsoft YaHei",system-ui,sans-serif;margin:0;background:#f4f6f9;color:#243244}
.wrap{max-width:920px;margin:0 auto;padding:28px 18px 60px}
h1{font-size:21px;margin:0 0 4px}h2{font-size:16px;margin:26px 0 10px}
.sub{color:#7a8699;font-size:13px}
.card{background:#fff;border:1px solid #e3e9f0;border-radius:10px;padding:18px 20px;margin-top:14px}
.badge{display:inline-block;padding:3px 12px;border-radius:20px;font-size:12.5px;font-weight:600}
.b-w{background:#e8f1ff;color:#1c6dd0}.b-ok{background:#e6f6ec;color:#1a7f37}.b-bad{background:#fdecec;color:#c0392b}
label{display:block;font-size:13px;color:#5a6b80;margin:12px 0 4px;font-weight:600}
input[type=text],input[type=password]{width:100%;padding:8px 10px;border:1px solid #ccd6e0;border-radius:7px;font-size:13.5px}
.chk{display:flex;align-items:center;gap:7px;margin-top:10px;font-size:13.5px;color:#3a4a5e}
.chk input{width:16px;height:16px}
button{margin-top:18px;background:#1c6dd0;color:#fff;border:0;border-radius:8px;padding:10px 30px;font-size:14.5px;font-weight:600;cursor:pointer}
button:disabled{background:#a9bed6;cursor:not-allowed}
pre{background:#101826;color:#cde3ff;padding:14px;border-radius:8px;font-size:12px;line-height:1.55;max-height:420px;overflow:auto;white-space:pre-wrap}
table{border-collapse:collapse;width:100%;font-size:13px}
td,th{border:1px solid #e3e9f0;padding:6px 10px;text-align:left}
th{background:#f2f6fa;color:#5a6b80}
.ok{color:#1a7f37;font-weight:600}.bad{color:#c0392b;font-weight:600}
.hint{font-size:12.5px;color:#8a94a6;margin-top:8px}
code{background:#eef2f7;padding:1px 6px;border-radius:4px;font-size:12.5px}
</style></head><body><div class="wrap">
<h1>AgentStackDyno 部署向导 <span id="envBadge" class="badge b-w">检测中…</span></h1>
<div class="sub">基于源码仓全量装配：核心服务 · 沙箱 Runner · Redis · mock · 观测栈 · 压测台 · 集群台账 ｜ 版本 <span id="ver">…</span></div>

<div class="card" id="formCard">
<h2 style="margin-top:0">部署参数</h2>
<form id="f" onsubmit="return run(this)">
<label>PostgreSQL 密码（必填，agent-pg 容器与各服务共用）</label>
<input type="password" name="pg_password" placeholder="留空则用 change_me_pg_password（不建议生产）">
<label>推理端点 OpenAI BASE（必填，如 http://192.0.2.10:8000/v1）</label>
<input type="text" name="openai_base" placeholder="http://192.0.2.10:8000/v1">
<label>模型名（必填，如 your-model-name）</label>
<input type="text" name="openai_model" placeholder="your-model-name">
<label>端点 API Key（本地 llama-server 可留空用 dummy）</label>
<input type="text" name="openai_key" placeholder="dummy">
<label>安装目录（建议保持默认；非默认时脚本自动对齐代码内路径）</label>
<input type="text" name="install_dir" value="/opt/agentstack">
<div class="chk"><input type="checkbox" name="with_obs" checked> 观测栈：Prometheus / Grafana / Langfuse（含 ClickHouse、MinIO 容器，约 5 个）</div>
<div class="chk"><input type="checkbox" name="with_mock" checked> mock 推理服务（:9301，mock 模式跑测需要）</div>
<div class="chk"><input type="checkbox" name="with_locust" checked> Locust 压测台（:8089）</div>
<div class="chk"><input type="checkbox" name="with_sbx_image" checked> 自动构建沙箱镜像 agent-sandbox:py311-v25</div>
<label>pip 镜像源</label><input type="text" name="pip_index" value="https://mirrors.aliyun.com/pypi/simple/">
<label>Docker 镜像加速（直连可用填 DISABLED）</label><input type="text" name="docker_mirror" value="docker.1ms.run">
<button id="runBtn" type="submit">开始部署</button>
<div class="hint">执行时长 10-25 分钟（含依赖下载与镜像拉取）；脚本幂等，失败修正后可重复执行。日志：/tmp/agentstack_wizard_install.log</div>
</form>
</div>

<div class="card" id="progCard" style="display:none">
<h2 style="margin-top:0">装配进度 <span id="runState"></span></h2>
<pre id="log">…</pre>
</div>

<div class="card" id="doneCard" style="display:none">
<h2 style="margin-top:0">自检结果</h2>
<div id="verifyBox">…</div>
</div>

<div class="card">
<h2 style="margin-top:0">说明</h2>
<div class="hint" style="font-size:13px;color:#5a6b80">
· 装配完成后打开 Portal <code>http://&lt;本机&gt;:8200</code>（admin 初始密码见自检结果，登录后请立即修改）。<br>
· 知识库默认空库：KB 类测试题需先在 Portal 上传语料。<br>
· 关闭观测栈时，Portal 中 Langfuse / Grafana / Prometheus / Locust 显示离线属预期。<br>
· 本向导面向单机 all-in-one 部署；多机/集群化部署属多机部署体系（离线资产不在本仓）。
</div></div>
</div>
<script>
async function j(u){const r=await fetch(u);return r.json()}
async function refreshEnv(){
  try{const x=await j('/api/env');if(!x.ok)throw 0;
    const e=x.env||{};const b=document.getElementById('envBadge');
    const map={fresh:['fresh · 裸系统','b-w'],deployed:['deployed · 已部署','b-ok'],partial:['partial · 残留态','b-bad']};
    const m=map[e.tier]||[e.tier||'未知','b-w'];
    b.textContent='环境：'+m[0];b.className='badge '+m[1];
    document.getElementById('ver').textContent=e.version||'?';
  }catch(e){const b=document.getElementById('envBadge');b.textContent='向导状态未知';b.className='badge b-bad'}
}
async function run(f){
  if(!confirm('开始全量装配？预计 10-25 分钟。'))return false;
  const fd=new FormData(f);const p=new URLSearchParams();
  fd.forEach((v,k)=>p.append(k,v));
  const r=await fetch('/run',{method:'POST',body:p});
  const x=await r.json();
  if(!x.ok){alert(x.error||'启动失败');return false}
  document.getElementById('formCard').style.display='none';
  document.getElementById('progCard').style.display='';
  pollLog();return false;
}
let polling=false;
async function pollLog(){
  if(polling)return;polling=true;
  try{
    for(;;){
      const x=await j('/api/log');
      document.getElementById('log').textContent=(x.lines||[]).join('\\n')||'…';
      document.getElementById('runState').innerHTML=x.running
        ?'<span class="badge b-w">执行中</span>'
        :(x.returncode===0?'<span class="badge b-ok">完成</span>':(x.returncode==null?'':'<span class="badge b-bad">退出码 '+x.returncode+'</span>'));
      if(!x.running){polling=false;break}
      await new Promise(r=>setTimeout(r,2500));
    }
    document.getElementById('formCard').style.display='';
    document.getElementById('doneCard').style.display='';
    refreshVerify();
  }catch(e){polling=false}
}
async function refreshVerify(){
  try{const x=await j('/api/verify');
    let h='<table><tr><th>服务/端口</th><th>状态</th></tr>';
    for(const[k,v]of Object.entries(x.services||{}))h+='<tr><td>'+k+'</td><td class="'+(v?'ok':'bad')+'">'+(v?'active':'inactive')+'</td></tr>';
    for(const[k,v]of Object.entries(x.ports||{}))h+='<tr><td>端口 '+k+'</td><td class="'+(v?'ok':'bad')+'">'+(v?'监听':'未监听')+'</td></tr>';
    h+='<tr><td>观测栈容器</td><td class="'+((x.obs_containers||[]).length?'ok':'bad')+'">'+((x.obs_containers||[]).join(', ')||'未运行')+'</td></tr></table>';
    const c=x.creds||{};
    if(Object.keys(c).length){h+='<h2>凭据（仅本次生成，请妥善保管）</h2><table>';
      for(const[k,v]of Object.entries(c))h+='<tr><td>'+k+'</td><td><code>'+v+'</code></td></tr>';
      h+='</table>';}
    document.getElementById('verifyBox').innerHTML=h;
  }catch(e){document.getElementById('verifyBox').textContent='自检失败'}
}
refreshEnv();setInterval(refreshEnv,15000);
if(location.search.indexOf('started=1')>=0){
  document.getElementById('formCard').style.display='none';
  document.getElementById('progCard').style.display='';pollLog();
}else{ // 已有历史安装时展示自检
  j('/api/log').then(x=>{if((x.lines||[]).length){document.getElementById('progCard').style.display='';document.getElementById('log').textContent=x.lines.slice(-30).join('\\n')}});
  j('/api/verify').then(x=>{if(x.tier!=='fresh'){document.getElementById('doneCard').style.display='';refreshVerify()}});
}
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, to):
        self.send_response(302)
        self.send_header("Location", to)
        self.end_headers()

    def do_GET(self):
        p = urllib.parse.urlsplit(self.path).path
        if p == "/api/env":
            self._send(200, json.dumps({"ok": True, "env": {"tier": tier(), "version": _version()}},
                                       ensure_ascii=False))
        elif p == "/api/log":
            with _LOCK:
                proc = STATE.get("proc")
                rc = proc.poll() if proc else None
                if proc and rc is not None and STATE.get("returncode") is None:
                    STATE["returncode"] = rc
            self._send(200, json.dumps({"running": running(),
                                        "returncode": STATE.get("returncode"),
                                        "lines": log_tail()}, ensure_ascii=False))
        elif p == "/api/verify":
            self._send(200, json.dumps(verify(), ensure_ascii=False))
        elif p == "/":
            self._send(200, PAGE, "text/html; charset=utf-8")
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        if self.path != "/run":
            return self._send(404, json.dumps({"error": "not found"}))
        try:
            n = int(self.headers.get("Content-Length", 0))
            form = urllib.parse.parse_qs(self.rfile.read(n).decode(), keep_blank_values=True)
            flat = {k: v[0] for k, v in form.items()}
            flat.update({k: True for k in form if k.startswith("with_")})
            ok, msg = start_install(flat)
            if ok:
                return self._redirect("/?started=1")
            self._send(200, json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
        except Exception as e:
            self._send(200, json.dumps({"ok": False, "error": str(e)[:200]}, ensure_ascii=False))

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print("[wizard] 开源部署向导 :%d  repo=%s" % (PORT, REPO))
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
