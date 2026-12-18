#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AgentStackDyno 运维门户 (Portal) v0.2
- 零第三方依赖（Python3 标准库），部署在 agent-01，端口 8200
- 顶部导航：总览(聚合大屏) / 服务导航(角色详情+外链) / 部署拓扑
- /console 内嵌 Agent 控制台（chatui），/task 反向代理到本机 orchestrator :8000
- /api/overview 服务端聚合：Prometheus 指标 + 服务健康探测 + 各节点容器数
- /api/series   CPU 趋势（Prometheus range query，最近 6 小时）
- /api/sess     会话级指标（v0.2，控制台画布：任务窗口内节点 CPU/内存 + Langfuse tokens）
- /lf-autologin Langfuse SSO 免登录（v0.3：后端代填账密换 session cookie），
                凭据取自 /etc/agentstack/agentstack.conf [langfuse] 段
- :3000         Langfuse 同构代理端口（v0.3，LFHandler 线程）：控制节点:3000 整站透明代理
                观测节点:3000，Next.js 根相对资源（/_next、/api）天然成立；SSO 后 302 到此入口
- :3400         Grafana 同构代理端口（v0.4，GFHandler 线程）：控制节点:3400 透明代理观测节点:3300，
                转发时注入 X-WEBAUTH-USER: admin（Grafana auth.proxy），免登录直达看板
- :4100         LiteLLM UI 同构代理端口（v0.5，LTHandler 线程）：控制节点:4100 透明代理本机 4000；
                /lt-autologin 代填 form 登录，303 响应的会话 cookie 种给浏览器后直达 /ui/
- /testcenter   测试中心 · 测试向导（v0.9）：Tab 三分区（发起/监控/报告）+ 套件预览 + 历史趋势 + 一键跑测 + SSE 实时画布。
- /testsets     测试集管理（v0.11）：独立二级页——题目库（任务 CRUD + 类型受控扩展 + 单题试跑）/ 套件管理（新建/改名/描述/删除/成员编辑）/ 导入导出（批次2：
                GET /api/testtasks/export.json?ids= 保真导出、/api/testtasks/export.csv、/api/testtasks/export/template.csv 模板；
                POST /api/testsets/import 与 /api/testsets/import_commit 预览确认制导入。判据 CSV 序列化为 DSL 单元格多行）。
                批次3 试跑：POST /api/testsets/dryrun{ id }（taskrun.run_one 同口径复用，user_id 隔离 dryrun-<id>-<ts>，
                与套件跑测双向互斥）、GET /api/testsets/dryrun/state（轮询；回显逐条判据 pass/detail + 答案摘要 + 计时）。
                POST /api/testrun/start（全局锁防并发）、GET /api/testrun/stream（SSE：
                任务事件 + 跑测窗口/常驻 节点 CPU/内存 + Langfuse tokens，模式可配）、
                GET /api/testrun/reports 与 /api/testrun/report（reports/ 目录直读）
"""
import csv
import http.client
import io
import i18n_ui
import settings_api
import aigen
import criteria as _crit
import dryruns as _dryruns
import looprecord as _rec
import publishing as _pub
import stability as _stab
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8200"))
BIND = os.environ.get("BIND", "0.0.0.0")
ORCH = "http://127.0.0.1:8000/task"

_CH_PW_CACHE = None


def _ch_password():
    """ClickHouse 口令：环境变量优先，其次读观测栈 .env。

    v4.1：不再用 "change_me_langfuse_ch" 兜底。真实环境的口令是
    prepare_components.sh 随机生成的，写死的默认值永远对不上——症状是
    "窗口 token/延迟恒为 0"，看起来像没数据，实际是连接被拒后被 except 吞了。
    """
    global _CH_PW_CACHE
    if _CH_PW_CACHE is not None:
        return _CH_PW_CACHE
    v = os.environ.get("LANGFUSE_CH_PASSWORD", "")
    if not v:
        path = os.environ.get("LANGFUSE_ENV_FILE") or "/opt/agentstack/langfuse/.env"
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    if line.startswith("CLICKHOUSE_PASSWORD="):
                        v = line.split("=", 1)[1].strip()
                        break
        except OSError:
            pass
    _CH_PW_CACHE = v
    return v



# ---- v3.7：登录会话与身份注入 ----
ENV_FILE = os.environ.get("ORCH_ENV_FILE") or "/opt/agentstack/orchestrator/.env"


def _read_internal_token():
    # v4.1：先认环境变量（测试网络/容器化部署不便改文件），再读编排器 .env
    env = os.environ.get("INTERNAL_TOKEN", "").strip()
    if env:
        return env
    try:
        with open(ENV_FILE, encoding="utf-8") as f:
            for line in f:
                if line.startswith("INTERNAL_TOKEN="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""

INTERNAL_TOKEN = _read_internal_token()
AUTH_WHITELIST = ("/login", "/login-submit", "/logout", "/api/version", "/healthz", "/favicon.ico", "/api/captcha/new", "/i18n.js")

# ---- v3.8：SVG 图形验证码（浏览器表单强制校验；API 客户端不带字段豁免，兼容 taskrun 多用户自动化登录）----
_CAPTCHA_TTL = 300
_captcha_store = {}


def _captcha_gen():
    import secrets as _s, base64 as _b64, time as _t, random as _r
    now = _t.time()
    for _k in [k for k, v in _captcha_store.items() if v[1] < now]:
        _captcha_store.pop(_k, None)
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    code = "".join(_s.choice(alphabet) for _ in range(4))
    cid = _s.token_urlsafe(8)
    _captcha_store[cid] = (code.lower(), now + _CAPTCHA_TTL)
    rnd = _r.Random(cid)
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="118" height="42">',
             '<rect width="118" height="42" fill="#eef3fa"/>']
    for _ in range(3):
        parts.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#9db6d8" stroke-width="1" opacity="0.7"/>'
                     % (rnd.randint(0, 118), rnd.randint(0, 42), rnd.randint(0, 118), rnd.randint(0, 42)))
    cols = ["#1e5aa8", "#16427d", "#2f6cb5", "#d97706"]
    for _i, _ch in enumerate(code):
        _x = 16 + _i * 26 + rnd.randint(-4, 4)
        _y = 29 + rnd.randint(-3, 3)
        parts.append('<text x="%d" y="%d" font-family="Georgia,serif" font-size="24" font-weight="bold" '
                     'fill="%s" transform="rotate(%d %d %d)">%s</text>'
                     % (_x, _y, cols[rnd.randint(0, 3)], rnd.randint(-24, 24), _x, _y, _ch))
    for _ in range(8):
        parts.append('<circle cx="%d" cy="%d" r="1.3" fill="#8aa5c8" opacity="0.8"/>'
                     % (rnd.randint(0, 118), rnd.randint(0, 42)))
    parts.append('</svg>')
    return cid, _b64.b64encode("".join(parts).encode()).decode()


def _captcha_verify(cid, code):
    import time as _t
    rec = _captcha_store.pop(cid or "", None)
    if not rec:
        return False
    code_l, exp = rec
    return exp >= _t.time() and (code or "").strip().lower() == code_l


LOGIN_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">__I18NHEAD__<title>登录 · AgentStack Portal</title>
<style>
*{box-sizing:border-box}
body{margin:0;font-family:"Microsoft YaHei","微软雅黑",sans-serif;min-height:100vh;display:flex;align-items:center;justify-content:center;position:relative;overflow:hidden;background:linear-gradient(135deg,#eef3f9 0%,#f7f9fc 55%,#e6eef9 100%)}
.bg-art{position:absolute;inset:0;width:100%;height:100%;pointer-events:none}
.card{position:relative;display:flex;width:860px;max-width:94vw;min-height:470px;border-radius:14px;overflow:hidden;box-shadow:0 12px 40px rgba(22,66,125,.16);background:#fff}
.brand{flex:0 0 42%;background:linear-gradient(160deg,#1e5aa8 0%,#16427d 72%,#123763 100%);color:#fff;padding:36px 32px;display:flex;flex-direction:column;position:relative;overflow:hidden}
.brand .logo{display:flex;align-items:center;gap:10px;font-size:19px;font-weight:700;letter-spacing:.5px}
.brand .logo .dot{width:11px;height:11px;border-radius:3px;background:#fff;opacity:.92;transform:rotate(45deg);flex-shrink:0}
.brand h2{font-size:24px;margin:40px 0 8px;font-weight:700;line-height:1.35}
.brand p{font-size:12.5px;opacity:.72;margin:0 0 20px;line-height:1.9}
.brand .art{margin-top:auto;opacity:.9}
.main{flex:1;padding:42px 46px;display:flex;flex-direction:column;justify-content:center}
.main h1{font-size:22px;color:#1a1a1a;margin:0 0 6px}
.main p.sub{font-size:13px;color:#6b7280;margin:0 0 22px}
.field{margin-bottom:15px}
.field label{display:block;font-size:13px;color:#2d3748;margin-bottom:6px}
.inp{display:flex;align-items:center;border:1px solid #c3d6ec;border-radius:8px;padding:0 12px;background:#fbfdff}
.inp:focus-within{border-color:#1e5aa8;box-shadow:0 0 0 3px rgba(30,90,168,.10)}
.inp svg{flex-shrink:0}
.inp input{flex:1;border:0;outline:0;background:transparent;padding:11px 10px;font-size:14px;min-width:0}
.cap-row{display:flex;gap:10px;align-items:stretch}
.cap-row .inp{flex:1}
.cap-img{border:1px solid #c3d6ec;border-radius:8px;cursor:pointer;flex-shrink:0;align-self:center}
.remember{display:flex;align-items:center;gap:6px;font-size:13px;color:#4a5568;margin:2px 0 18px;cursor:pointer}
.remember input{width:auto;cursor:pointer}
button.go{width:100%;padding:12px;border:0;border-radius:8px;background:#1e5aa8;color:#fff;font-size:15px;letter-spacing:6px;cursor:pointer}
button.go:hover{background:#16427d}
.err{margin:0 0 12px;font-size:13px;color:#c53030;display:none}
@media(max-width:760px){.brand{display:none}.card{width:430px}}
/* v4.35：登录页语言切换（右上角悬浮胶囊） */
.lang-tg{position:fixed;top:18px;right:20px;z-index:20;min-width:48px;height:30px;border-radius:15px;
  border:1px solid #c3d6ec;background:#fff;color:#1e5aa8;font-size:13px;font-weight:600;cursor:pointer;
  font-family:inherit;box-shadow:0 2px 10px rgba(22,66,125,.10)}
.lang-tg:hover{border-color:#1e5aa8;background:#f2f7fd}
/* 英文按钮文字更长，收掉中文标题用的 6px 字距 */
html[lang="en"] button.go{letter-spacing:1px;font-size:14.5px}
</style></head><body>
<button class="lang-tg" id="asdLang" type="button" title="Switch to English / 切换到英文">EN</button>
<svg class="bg-art" viewBox="0 0 1440 900" preserveAspectRatio="xMidYMid slice" xmlns="http://www.w3.org/2000/svg">
  <defs>
    <pattern id="g" width="52" height="52" patternUnits="userSpaceOnUse">
      <path d="M52 0H0V52" fill="none" stroke="#1e5aa8" stroke-opacity="0.055"/>
    </pattern>
  </defs>
  <rect width="1440" height="900" fill="url(#g)"/>
  <circle cx="180" cy="760" r="260" fill="#1e5aa8" opacity="0.05"/>
  <circle cx="1300" cy="120" r="300" fill="#1e5aa8" opacity="0.05"/>
  <g fill="none" stroke="#1e5aa8" stroke-opacity="0.16">
    <polyline points="120,180 320,120 520,200 720,140"/>
    <polyline points="960,720 1160,640 1340,700"/>
    <polyline points="200,560 380,640 560,580"/>
    <circle cx="120" cy="180" r="6" fill="#1e5aa8" fill-opacity="0.2" stroke="none"/>
    <circle cx="720" cy="140" r="6" fill="#1e5aa8" fill-opacity="0.2" stroke="none"/>
    <circle cx="1160" cy="640" r="6" fill="#1e5aa8" fill-opacity="0.2" stroke="none"/>
    <circle cx="200" cy="560" r="6" fill="#1e5aa8" fill-opacity="0.2" stroke="none"/>
  </g>
  <g fill="none" stroke="#1e5aa8" stroke-opacity="0.13" stroke-width="1.5">
    <rect x="1060" y="240" width="90" height="90" rx="10" transform="rotate(18 1105 285)"/>
    <rect x="280" y="300" width="60" height="60" rx="8" transform="rotate(-14 310 330)"/>
    <path d="M840 420 l46 -26 46 26 v52 l-46 26 -46 -26 z"/>
  </g>
</svg>
<div class="card">
  <div class="brand">
    <div class="logo"><span class="dot"></span>AgentStack<span style="opacity:.55">&nbsp;Dyno</span></div>
    <h2>智能体系统<br>测试平台</h2>
    <p>Agent 任务级测试 · 多用户隔离<br>集群弹性伸缩 · 全链路可观测</p>
    <div class="art">
      <svg width="240" height="150" viewBox="0 0 240 150" fill="none" xmlns="http://www.w3.org/2000/svg">
        <g stroke="#ffffff" stroke-opacity="0.55" stroke-width="1.4">
          <rect x="26" y="66" width="52" height="52" rx="9" transform="rotate(-12 52 92)"/>
          <rect x="150" y="30" width="42" height="42" rx="8" transform="rotate(14 171 51)"/>
          <path d="M92 110 l30 -17 30 17 v34 l-30 17 -30 -17 z"/>
          <line x1="70" y1="96" x2="100" y2="118"/>
          <line x1="164" y1="58" x2="140" y2="100"/>
        </g>
        <circle cx="100" cy="118" r="5" fill="#fff" opacity="0.8"/>
        <circle cx="164" cy="58" r="5" fill="#fff" opacity="0.8"/>
        <circle cx="40" cy="132" r="3.5" fill="#fff" opacity="0.5"/>
        <circle cx="216" cy="104" r="3.5" fill="#fff" opacity="0.5"/>
      </svg>
    </div>
  </div>
  <div class="main">
    <h1>欢迎登录</h1><p class="sub">请使用平台账号登录 AgentStack Portal</p>
    <p class="err" id="e">__ERR__</p>
    <form method="post" action="/login-submit">
      <input type="hidden" name="captcha_id" value="__CAPTCHA_ID__">
      <div class="field"><label>用户名</label>
        <div class="inp"><svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="#8aa5c8" stroke-width="1.5"><circle cx="8" cy="5" r="3"/><path d="M2 14c0-3 2.7-5 6-5s6 2 6 5"/></svg><input name="u" autofocus autocomplete="username" placeholder="请输入用户名"></div></div>
      <div class="field"><label>密码</label>
        <div class="inp"><svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="#8aa5c8" stroke-width="1.5"><rect x="3" y="7" width="10" height="7" rx="1.5"/><path d="M5 7V5a3 3 0 0 1 6 0v2"/></svg><input name="p" type="password" autocomplete="current-password" placeholder="请输入密码"></div></div>
      <div class="field"><label>验证码</label>
        <div class="cap-row">
          <div class="inp"><svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="#8aa5c8" stroke-width="1.5"><path d="M8 1.5 14 4v4c0 3.4-2.6 5.9-6 6.5C4.6 13.9 2 11.4 2 8V4z"/></svg><input name="captcha_code" placeholder="请输入验证码" maxlength="4"></div>
          <img class="cap-img" id="capImg" width="118" height="42" title="点击刷新验证码" src="data:image/svg+xml;base64,__CAPTCHA_B64__" onclick="capRefresh()">
        </div></div>
      <label class="remember"><input type="checkbox" name="remember" value="1">记住我（登录会话延长至 30 天）</label>
      <button class="go" type="submit">立即登录</button>
    </form>
  </div>
</div>
<script>
function capRefresh(){
  fetch("/api/captcha/new").then(r=>r.json()).then(j=>{
    document.getElementById("capImg").src="data:image/svg+xml;base64,"+j.svg;
    document.querySelector("input[name=captcha_id]").value=j.id;
  }).catch(()=>{});
}
</script>
__I18NJS__
</body></html>"""


def _cookie_token(headers):
    raw = headers.get("Cookie") or ""
    for part in raw.split(";"):
        k, _, v = part.strip().partition("=")
        if k == "as_session":
            return v
    return ""


def _ui_lang(headers):
    """界面语言（cookie ui_lang）；只用于服务端产出的文案（手册目录、API 错误），默认中文。"""
    raw = headers.get("Cookie") or ""
    for part in raw.split(";"):
        k, _, v = part.strip().partition("=")
        if k == "ui_lang" and v in ("zh", "en"):
            return v
    return "zh"


def _sess_user(headers):
    """会话令牌 → 用户（带进程内缓存，落在 settings_api.auth_user_for_token）。"""
    return settings_api.auth_user_for_token(_cookie_token(headers))


def _is_loopback(handler):
    try:
        peer = (handler.client_address or ("", 0))[0]
    except Exception:
        return False
    return peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1")


def _auth_gate(handler):
    """登录闸：返回 None=放行；返回 (code, body, ctype)=已拦截。"""
    path = handler.path.split("?", 1)[0]
    if path.startswith(AUTH_WHITELIST) or path == "/login-submit":
        return None
    # v4.3：服务发现给本机进程间调用（编排器挂接 MCP；4.4 沙箱寻址复用）。
    # 只放行回环来源，外部仍要登录——节点名/端口/能力清单属拓扑信息。
    if path == "/api/registry/resolve" and _is_loopback(handler):
        return None
    user = _sess_user(handler.headers)
    if user:
        return None
    if path.startswith("/api/"):
        return (401, json.dumps({"error": "未登录或会话过期"}), "application/json; charset=utf-8")
    return (302, "/login", "redirect")



try:
    _BOOT = settings_api.auth_bootstrap()
    if _BOOT.get("bootstrap"):
        print("[v3.7] users 表首启初始化完成，admin 初始密码见 %s" % _BOOT["bootstrap"])
except Exception as _e:
    print("[v3.7] auth_bootstrap 跳过:", _e)

CHATUI_FILE = "/opt/agentstack/chatui/index.html"

# ---- v3.3 拓扑参数化：/etc/agentstack/cluster.json（部署向导装配时从 inventory 生成）优先；
# 缺省回退内置 主节点常量（兼容存量环境直跑）。节点名/IP/服务地址一律由此派生，禁止再硬编码。 ----
CLUSTER_JSON = os.environ.get("CLUSTER_JSON", "/etc/agentstack/cluster.json")


def _load_topology():
    d = {"self_ip": "192.0.2.10",
         "prom": "http://192.0.2.13:9090",
         "grafana_origin": "http://192.0.2.13:3300",
         "langfuse": "http://192.0.2.13:3000",
         "locust": "http://192.0.2.13:8089",
         "llm_name": "your-model-name", "llm_host": "192.0.2.50:8001",
         "data_ip": "192.0.2.11", "sandbox_ip": "192.0.2.12",
         "nodes": [
             {"name": "agent-01", "ip": "192.0.2.10", "role": "orch"},
             {"name": "agent-02", "ip": "192.0.2.11", "role": "data"},
             {"name": "agent-02b", "ip": "192.0.2.12", "role": "sandbox"},
             {"name": "agent-03", "ip": "192.0.2.13", "role": "obs"}]}
    try:
        with open(CLUSTER_JSON, encoding="utf-8") as f:
            _ov = json.load(f)
        for k, v in _ov.items():
            if v:
                d[k] = v
    except Exception:
        pass
    return d


_TOPO = _load_topology()
SELF_IP = _TOPO["self_ip"]

# ---- v3.4 版本串：release 根 VERSION 文件（与部署载荷名一致，如 v3.4）。
# 界面版本串与包名严格同源；缺失即提示旧现场。 ----
RELEASE_VERSION = os.environ.get("RELEASE_VERSION", "")
if not RELEASE_VERSION:
    try:
        with open("/opt/agentstack/release/VERSION", encoding="utf-8") as _fv:
            RELEASE_VERSION = _fv.read().strip()
    except Exception:
        RELEASE_VERSION = "未知(缺VERSION)"
PROM = _TOPO["prom"]

# ---------------- 知识库管理页（v3.4 自 v0.8 原样移植，配色按白底浅色纪律适配） ----------------
def _esc(s):
    """HTML 转义（v3.4-T3 上移至最前：页面壳 _page_shell 在模块装配期即用）"""
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ---------------- v4.35：界面双语（zh / en） ----------------
# 设计取舍：文案字典放在 i18n_ui.py，翻译在浏览器侧完成（文本节点 + 属性 + MutationObserver），
# 只有三个接入点：① 页面壳注入引擎与右上角切换按钮；② /i18n.js 供 chatui 复用；
# ③ /api/manual/list 按语言返回手册目录。服务端不存语言状态，只认 cookie：ui_lang=zh|en。
# 这样做的好处是覆盖 JS 动态渲染出来的文案（表格、状态徽标、弹窗），代价是首屏要做一次替换，
# 因此 <head> 里先给 <html> 加 i18n-wait 把 body 藏起来，替换完再显示（3 秒兜底强制显示）。

_I18N_BOOT = (
    '<script>(function(){try{var m=/(?:^|; )ui_lang=(zh|en)/.exec(document.cookie);'
    'var l=m?m[1]:"zh";window.__ASD_LANG0=l;'
    'if(l==="en"){document.documentElement.className+=" i18n-wait";document.documentElement.lang="en";}'
    '}catch(e){}})();</script>'
    '<script>setTimeout(function(){document.documentElement.classList.remove("i18n-wait");},3000);</script>'
)

# 右上角语言切换按钮（显示「目标语言」：中文界面显示 EN，英文界面显示 中文）
_I18N_BTN = (
    '<button class="blang" id="asdLang" type="button" title="Switch to English / 切换到英文">EN</button>'
)

_I18N_CORE = r"""
(function(){
  if(window.__ASD_I18N__) return; window.__ASD_I18N__=1;
  var D=window.__ASD_DICT||{}, R=window.__ASD_RULES||[];
  var PAT=[]; for(var i=0;i<R.length;i++){ try{ PAT.push([new RegExp(R[i][0]),R[i][1]]); }catch(e){} }
  var SKIP=('SCRIPT,STYLE,CODE,PRE,TEXTAREA,SVG,NOSCRIPT').split(',');
  var ATTRS=['placeholder','title','alt','aria-label'];
  var tstore=new WeakMap(), astore=new WeakMap();
  var _cm=/(?:^|; )ui_lang=(zh|en)/.exec(document.cookie||'');
  var on=((window.__ASD_LANG0||(_cm?_cm[1]:'zh'))==='en'), titleOrig=null;

  function norm(s){ return String(s).replace(/\s+/g,' ').trim(); }
  function look(s){
    var t=norm(s); if(!t) return null;
    if(Object.prototype.hasOwnProperty.call(D,t)) return D[t];
    for(var i=0;i<PAT.length;i++){ if(PAT[i][0].test(t)) return t.replace(PAT[i][0],PAT[i][1]); }
    return null;
  }
  function skipEl(el){
    if(!el) return true;
    if(el.nodeType!==1) el=el.parentNode;
    if(!el||el.nodeType!==1) return true;
    if(SKIP.indexOf(el.nodeName)>=0) return true;
    return !!(el.closest && el.closest('[data-noi18n],.noi18n'));
  }
  function doText(n){
    if(!n||n.nodeType!==3) return;
    if(skipEl(n.parentNode)) return;
    var cur=n.nodeValue, hit=look(cur);
    if(hit===null||hit===cur) return;
    /* 保留原始首尾空白：中文常靠这个空格与相邻元素分隔，丢了会粘成 "Test tasks139" */
    var lead=(cur.match(/^\s*/)||[''])[0], trail=(cur.match(/\s*$/)||[''])[0];
    if(lead.length+trail.length>cur.length){ lead=''; trail=''; }
    var val=lead+hit+trail;
    var rec=tstore.get(n);
    if(!rec||rec[1]!==cur) tstore.set(n,[cur,val]);
    n.nodeValue=val;
  }
  function doEl(el){
    if(!el||el.nodeType!==1) return;
    if(el.nodeName!=='TEXTAREA'&&skipEl(el)) return;
    for(var i=0;i<ATTRS.length;i++){
      var a=ATTRS[i], v=el.getAttribute&&el.getAttribute(a);
      if(!v) continue;
      var hit=look(v); if(hit===null||hit===v) continue;
      var m=astore.get(el)||{};
      if(!m[a]||m[a][1]!==v) m[a]=[v,hit];
      astore.set(el,m); el.setAttribute(a,hit);
    }
  }
  function walk(root){
    if(!root) return;
    if(root.nodeType===3){ doText(root); return; }
    if(root.nodeType!==1&&root.nodeType!==9&&root.nodeType!==11) return;
    if(root.nodeType===1&&skipEl(root)) return;
    var w=document.createTreeWalker(root,NodeFilter.SHOW_TEXT|NodeFilter.SHOW_ELEMENT,null);
    var n,buf=[]; while((n=w.nextNode())) buf.push(n);
    for(var i=0;i<buf.length;i++){ if(buf[i].nodeType===3) doText(buf[i]); else doEl(buf[i]); }
  }
  function restore(){
    if(!document.body) return;
    var w=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT,null),n,buf=[];
    while((n=w.nextNode())) buf.push(n);
    for(var i=0;i<buf.length;i++){ var r=tstore.get(buf[i]); if(r&&r[1]===buf[i].nodeValue) buf[i].nodeValue=r[0]; }
    var els=document.querySelectorAll('*');
    for(var k=0;k<els.length;k++){
      var m=astore.get(els[k]); if(!m) continue;
      for(var a in m){ if(els[k].getAttribute(a)===m[a][1]) els[k].setAttribute(a,m[a][0]); }
    }
  }
  function trTitle(t){
    if(!t) return t;
    if(t.indexOf('AgentStackDyno ')==0){
      var rest=t.slice(15), h=look(rest);
      return h?('AgentStackDyno '+h):t;
    }
    var h2=look(t); return h2||t;
  }
  function syncBtn(){
    var b=document.getElementById('asdLang'); if(!b) return;
    b.textContent = on?'\u4e2d\u6587':'EN';
    b.title = on?'Switch to Chinese / \u5207\u6362\u5230\u4e2d\u6587':'Switch to English / \u5207\u6362\u5230\u82f1\u6587';
    b.setAttribute('aria-label', b.title);
  }
  function apply(v,persist){
    on=(v==='en');
    document.documentElement.lang = on?'en':'zh-CN';
    if(on){ walk(document.body); } else { restore(); }
    if(document.title){
      if(!titleOrig) titleOrig=document.title;
      document.title = on?trTitle(titleOrig):titleOrig;
    }
    if(persist!==false){
      try{ document.cookie='ui_lang='+v+'; path=/; max-age=31536000; SameSite=Lax'; }catch(e){}
      try{ localStorage.setItem('ui_lang',v); }catch(e){}
    }
    syncBtn();
    document.documentElement.classList.remove('i18n-wait');
    try{ document.dispatchEvent(new CustomEvent('asd:lang',{detail:{lang:v}})); }catch(e){}
  }
  var mo=new MutationObserver(function(ms){
    if(!on) return;
    for(var i=0;i<ms.length;i++){
      var m=ms[i];
      if(m.type==='characterData'){ doText(m.target); }
      else if(m.type==='childList'){
        for(var j=0;j<m.addedNodes.length;j++){ var nd=m.addedNodes[j]; if(nd.nodeType===3||nd.nodeType===1) walk(nd); }
      }
    }
  });
  function boot(){
    if(!document.body) return;
    var b=document.getElementById('asdLang');
    if(b&&!b.__asdBound){ b.__asdBound=1; b.addEventListener('click',function(e){ e.preventDefault(); apply(on?'zh':'en'); }); }
    if(on) walk(document.body);
    if(document.title){ titleOrig=document.title; if(on) document.title=trTitle(titleOrig); }
    syncBtn();
    document.documentElement.classList.remove('i18n-wait');
    try{ mo.observe(document.body,{childList:true,subtree:true,characterData:true}); }catch(e){}
  }
  window.asdI18n={get:function(){return on?'en':'zh';},set:function(v){apply(v);}};
  window.addEventListener('storage',function(e){ if(e.key==='ui_lang'&&e.newValue) apply(e.newValue,false); });
  if(document.readyState==='loading'){ document.addEventListener('DOMContentLoaded',boot); } else { boot(); }
})();
"""

_I18N_DATA = ("window.__ASD_DICT=%s;window.__ASD_RULES=%s;"
              % (json.dumps(i18n_ui.ZH2EN, ensure_ascii=False).replace("</", "<\\/"),
                 json.dumps(i18n_ui.RULES, ensure_ascii=False).replace("</", "<\\/")))
_I18N_JS = "<script>" + _I18N_DATA + _I18N_CORE + "</script>"
I18N_JS_FILE = _I18N_DATA + _I18N_CORE      # /i18n.js 原样送出（chatui 复用同一份词典）



# ---------------- T3 信息架构重设计：全站统一页面壳（左侧边栏 + 设计 token 单一来源） ----------------
# 样式只有这一份（定案：单文件 + 公共壳函数）；六个一级导航按用户旅程排列；
# 版本串在壳内单点注入；URL 与 /api 契约全部保持不变。
PORTAL_CSS = r"""
:root{--blue:#1e5aa8;--blue-d:#16427d;--blue-l:#e8f0fa;--bg:#f5f7fa;--card:#fff;--ink:#2d3748;
--mut:#6b7280;--line:#d9e2ec;--ok:#2f855a;--warn:#b7791f;--bad:#c53030;--code:#f0f4f9}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:"Microsoft YaHei",system-ui,sans-serif;background:var(--bg);color:var(--ink);font-size:14px;display:flex;flex-direction:column;min-height:100vh}
/* 科技蓝顶栏 banner（T3 观感回归：品牌 + 版本单点；纯 CSS 无图片依赖） */
.banner{height:64px;flex:none;display:flex;align-items:center;gap:14px;padding:0 22px;position:sticky;top:0;overflow:visible;z-index:100;background:linear-gradient(115deg,#0a2a5e 0%,#1e5aa8 52%,#2f7fd4 100%);box-shadow:0 2px 12px rgba(10,42,94,.35)}
.banner::before{content:"";position:absolute;inset:0;background:radial-gradient(circle at 86% 15%,rgba(122,196,255,.30) 0,transparent 42%),radial-gradient(circle at 68% 130%,rgba(64,150,238,.28) 0,transparent 46%),repeating-linear-gradient(90deg,rgba(255,255,255,.05) 0 1px,transparent 1px 76px),repeating-linear-gradient(0deg,rgba(255,255,255,.05) 0 1px,transparent 1px 76px)}
.banner>*{position:relative}
.blogo{display:flex;align-items:center;gap:11px;text-decoration:none}
.bmark{width:35px;height:35px;border-radius:9px;background:linear-gradient(150deg,#6fb9ff,#1d4f96);display:flex;align-items:center;justify-content:center;box-shadow:inset 0 0 0 1px rgba(255,255,255,.4),0 2px 8px rgba(0,0,0,.28);flex:none}
.bname{color:#fff;font-size:19px;font-weight:700;letter-spacing:.4px;line-height:1.15;text-shadow:0 1px 3px rgba(0,0,0,.28)}
.bname small{display:block;font-size:10.5px;font-weight:400;color:#bcd6f5;letter-spacing:1.6px;margin-top:2px}
.bsp{flex:1}
.bver{color:#e2eefc;font-size:12px;border:1px solid rgba(255,255,255,.42);border-radius:14px;padding:4px 13px;background:rgba(255,255,255,.13);font-family:Consolas,monospace}
.bhelp{display:inline-flex;align-items:center;gap:6px;color:#e2eefc;font-size:12.5px;cursor:pointer;
  border:1px solid rgba(255,255,255,.42);border-radius:14px;padding:4px 13px;background:rgba(255,255,255,.13);
  text-decoration:none;white-space:nowrap;transition:background .15s,border-color .15s}
.bhelp:hover{background:rgba(255,255,255,.24);border-color:rgba(255,255,255,.75)}
.bhelp svg{width:14px;height:14px;flex:none}
/* v4.35：右上角语言切换（与「帮助」同款胶囊，中文界面显示 EN、英文界面显示 中文） */
.blang{display:inline-flex;align-items:center;justify-content:center;min-width:46px;height:26px;
  color:#e2eefc;font-size:12.5px;font-weight:600;cursor:pointer;font-family:inherit;
  border:1px solid rgba(255,255,255,.42);border-radius:14px;padding:0 12px;background:rgba(255,255,255,.13);
  white-space:nowrap;transition:background .15s,border-color .15s}
.blang:hover{background:rgba(255,255,255,.24);border-color:rgba(255,255,255,.75)}
/* 首屏防闪烁：cookie 已是 en 时先藏 body，翻译完成由引擎摘掉 */
html.i18n-wait body{visibility:hidden}
/* 英文侧栏词更长（Deployment & Ops / Authoritative Suite），仅英文态放宽，中文态布局不变 */
html[lang="en"] .side{width:214px}
/* 手册抽屉：右侧滑出面板 */
.mdraw{position:fixed;top:0;right:0;width:min(760px,94vw);height:100vh;background:#fff;z-index:120;
  box-shadow:-6px 0 26px rgba(10,42,94,.22);transform:translateX(102%);transition:transform .22s ease;
  display:flex;flex-direction:column}
.mdraw.on{transform:translateX(0)}
.mdraw .mhead{flex:none;display:flex;align-items:center;gap:10px;padding:14px 18px;
  background:linear-gradient(115deg,#0a2a5e,#1e5aa8);color:#fff}
.mdraw .mhead .mt{flex:1;font-size:15px;font-weight:600}
.mdraw .mx{flex:none;width:28px;height:28px;border:1px solid rgba(255,255,255,.4);background:rgba(255,255,255,.14);
  color:#fff;border-radius:6px;cursor:pointer;font-size:17px;line-height:1}
.mdraw .mx:hover{background:rgba(255,255,255,.28)}
.mdraw .mbody{flex:1;overflow:auto;padding:16px 18px 28px}
.mdraw .mgroup{margin:0 0 16px}
.mdraw .mgroup h4{margin:0 0 8px;font-size:12.5px;color:#1e5aa8;font-weight:600;letter-spacing:.4px}
.mdraw .mlink{display:block;padding:8px 10px;margin:0 0 5px;border:1px solid #dbe6f3;border-radius:8px;
  background:#f7fafd;color:#2d3748;text-decoration:none;font-size:13.5px;transition:background .13s,border-color .13s}
.mdraw .mlink:hover{background:#eaf2fb;border-color:#1e5aa8;color:#1e5aa8}
.mdraw .mlink .mk{font-size:11.5px;color:#7b8794;display:block;margin-top:2px}
.mdraw .mempty{color:#7b8794;font-size:13px;padding:10px 0}
.mdraw iframe{flex:1;width:100%;border:0;height:100%}
.mmask{position:fixed;inset:0;background:rgba(10,42,94,.32);z-index:110;display:none}
.mmask.on{display:block}
.layout{display:flex;flex:1;min-height:0}
.side{width:196px;flex:none;background:var(--card);border-right:1px solid var(--line);position:sticky;top:64px;height:calc(100vh - 64px);display:flex;flex-direction:column}
.side nav{display:flex;flex-direction:column;padding:10px 8px;gap:2px}
.side nav a{display:flex;align-items:center;gap:9px;padding:9px 12px;border-radius:8px;color:var(--ink);text-decoration:none;font-size:14.5px;font-weight:600;border-left:3px solid transparent;white-space:nowrap;overflow:hidden;position:relative}
.side nav a:hover{background:var(--blue-l)}
.side nav a.on{background:var(--blue-l);color:var(--blue-d);font-weight:700;border-left-color:var(--blue)}
.side nav a .ic{width:18px;height:18px;flex:none;display:flex;align-items:center;justify-content:center}
.side nav a .ic svg{display:block}
.side nav a .txt{flex:1;overflow:hidden;text-overflow:ellipsis}
/* 侧栏折叠：点 << 收起为纯图标列（进入智能对话页自动折叠，状态记忆在 localStorage） */
.sfold{margin:8px 8px 0;display:flex;align-items:center;gap:8px;justify-content:flex-end;background:none;border:1px solid transparent;border-radius:8px;color:var(--mut);font-size:16px;padding:6px 8px;cursor:pointer;width:calc(100% - 16px);box-sizing:border-box}
.sfold:hover{background:var(--blue-l);color:var(--blue-d)}
.sfold .fm{font-size:12.5px;font-weight:600}
.side.min{width:54px}
.side.min .sfold{justify-content:center;padding:6px 0}
.side.min .sfold .fm{display:none}
.side.min nav a{justify-content:center;padding:10px 0;overflow:visible}
.side.min nav a .txt{display:none}
.side.min nav a:hover::after{content:attr(data-tip);position:absolute;left:60px;top:50%;transform:translateY(-50%);background:#1f2c47;color:#fff;font-size:12px;font-weight:400;padding:4px 10px;border-radius:6px;white-space:nowrap;z-index:50;box-shadow:0 3px 10px rgba(0,0,0,.25)}
/* 侧栏二级菜单：测试中心 → 测试向导 / 测试集管理（折叠态隐藏） */
.side nav a.subnav{padding:6px 12px 6px 41px;font-size:12.5px;font-weight:500;color:var(--mut);border-left:3px solid transparent;border-radius:0 8px 8px 0}
.side nav a.subnav:hover{background:var(--blue-l);color:var(--blue-d)}
.side nav a.subnav.on{color:var(--blue-d);font-weight:700;background:var(--blue-l);border-left-color:var(--blue)}
.side.min nav a.subnav{display:none}
.main{flex:1;min-width:0;display:flex;flex-direction:column}
.wrap{width:100%;max-width:1200px;margin:0 auto;padding:20px 24px 10px}
.foot{color:var(--mut);font-size:11.5px;text-align:center;padding:16px 0 22px;margin-top:auto}
.pagehead{display:flex;align-items:center;gap:12px;margin-bottom:14px;flex-wrap:wrap}
.pagehead h2{font-size:20px;color:var(--blue-d)}
.pagehead .sub{color:var(--mut);font-size:12.5px}
/* ---- 列表分页组件（Portal 通用） ---- */
.pager{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:10px;
  padding:9px 12px;background:var(--bg-soft,var(--panel-soft,#f7f9fc));border:1px solid var(--line);
  border-radius:6px;font-size:12.5px;color:var(--mut)}
.pager .pg-info{font-weight:600;color:var(--blue-d)}
.pager button{min-width:30px;padding:3px 8px;font-size:12.5px;margin:0}
.pager button[disabled]{opacity:.42;cursor:not-allowed}
.pager select{font-size:12.5px;padding:2px 6px}
.pager .pg-gap{color:var(--mut);padding:0 2px}
.pager .pg-cur{background:var(--blue);color:#fff;border-color:var(--blue)}
.pager select.pg-size{font-size:12.5px}
.badge{display:inline-block;border-radius:14px;padding:3px 12px;font-size:12px;border:1px solid var(--line);background:#fff;color:var(--mut)}
.badge.ok{background:#f0faf3;border-color:var(--ok);color:var(--ok)}
.badge.w{background:#fdf6ec;border-color:var(--warn);color:var(--warn)}
.badge.bad{background:#fdf1f1;border-color:var(--bad);color:var(--bad)}
.mut{color:var(--mut)}
.tipq{position:relative;display:inline-block;margin-left:6px;vertical-align:middle}
.tipq>.q{display:inline-block;width:15px;height:15px;border-radius:50%;background:#d9e2ec;color:#3d4f76;text-align:center;line-height:15px;font-size:11px;cursor:help}
.tipq>.t{display:none;position:absolute;left:20px;top:-10px;z-index:60;width:340px;background:#fff;border:1px solid #d9e2ec;border-radius:8px;padding:8px 10px;font-size:12px;color:#1b2a4a;box-shadow:0 6px 18px rgba(27,42,74,.12)}
.tipq:hover>.t{display:block}
h2.sect{font-size:15.5px;margin:28px 0 14px;color:var(--ink);border-left:4px solid #1d4ed8;padding-left:11px;line-height:1.35;border-bottom:1px solid #e7edf6;padding-bottom:9px}
.grid{display:grid;gap:14px}
.kpis{grid-template-columns:repeat(auto-fit,minmax(170px,1fr))}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;position:relative}
.kpi b{font-size:26px;color:var(--blue-d)}
.kpi small{display:block;color:var(--mut);margin-top:2px;font-size:12px}
.kpi .dot{position:absolute;top:14px;right:14px;width:9px;height:9px;border-radius:50%;background:var(--ok)}
.kpi .dot.bad{background:var(--bad)}
.nodes{grid-template-columns:repeat(auto-fit,minmax(240px,1fr))}
.node{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.node h4{font-size:14.5px;display:flex;align-items:center;gap:8px}
.node .ip{color:var(--mut);font-size:11.5px;font-family:Consolas,monospace}
.node .role{font-size:11.5px;color:var(--blue);background:var(--blue-l);border-radius:4px;padding:1px 8px;margin-left:auto}
.bar{height:6px;border-radius:3px;background:#edf1f9;margin:6px 0 2px;overflow:hidden}
.bar i{display:block;height:100%;border-radius:3px;background:linear-gradient(90deg,#36c98e,#12b76a)}
.bar i.w{background:linear-gradient(90deg,#ffd166,#f4a100)}
.bar i.c{background:linear-gradient(90deg,#ff8f8f,#e5484d)}
.bl{display:flex;justify-content:space-between;font-size:11.5px;color:var(--mut);margin-top:6px}
.conts{margin-top:10px;font-size:11.5px;color:var(--mut);border-top:1px dashed var(--line);padding-top:8px;line-height:1.8}
.conts b{color:var(--ink)}
.panel{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px 18px;box-shadow:0 1px 4px rgba(30,90,168,.09)}
.panel h3{font-size:14.5px;margin-bottom:10px}
.legend{display:flex;gap:16px;font-size:11.5px;color:var(--mut);flex-wrap:wrap}
.legend i{display:inline-block;width:14px;height:4px;border-radius:2px;margin-right:5px;vertical-align:middle}
.svcs{grid-template-columns:repeat(auto-fit,minmax(220px,1fr))}
.svc{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;display:flex;gap:10px;align-items:flex-start;text-decoration:none;color:inherit;transition:.15s}
.svc:hover{border-color:var(--blue);box-shadow:0 4px 14px rgba(30,90,168,.12)}
.svc .st{width:9px;height:9px;border-radius:50%;margin-top:5px;flex:none}
.svc .st.ok{background:var(--ok);box-shadow:0 0 0 3px rgba(47,133,90,.15)}
.svc .st.bad{background:var(--bad)}
.svc b{font-size:13.5px}
.svc small{display:block;color:var(--mut);font-size:11.5px;margin-top:3px}
.links{grid-template-columns:repeat(auto-fill,minmax(280px,1fr))}
.lnk{background:linear-gradient(180deg,#fff,#f7faff);border:1px solid var(--line);border-radius:10px;padding:16px 18px;text-decoration:none;color:inherit;display:block;transition:.15s}
.lnk:hover{border-color:var(--blue);transform:translateY(-2px);box-shadow:0 6px 18px rgba(30,90,168,.14)}
.lnk b{font-size:14.5px}
.lnk p{color:var(--mut);font-size:12.5px;margin-top:6px;line-height:1.6}
.lnk .go{color:var(--blue);font-size:12px;margin-top:10px;display:inline-block}
.topo{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px}
table{width:100%;border-collapse:collapse;font-size:13px}
th{background:var(--code);text-align:left;padding:9px 12px;color:var(--mut);font-weight:600;border-bottom:1px solid var(--line)}
td{padding:9px 12px;border-bottom:1px solid #eef2fa;vertical-align:top}
tr:hover td{background:rgba(30,90,168,.04)}
.tag{display:inline-block;border-radius:4px;padding:1px 8px;font-size:12px;font-weight:700}
.tag.p{background:#e7f8f0;color:#0e9355}.tag.f{background:#feeceb;color:#c62a2f}.tag.w{background:#fff6e0;color:#9a6b00}
.jline{color:var(--mut);font-size:12px;line-height:1.7}
.jline b{color:var(--ink)}
.mono{font-family:Consolas,monospace}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
input[type=text],input[type=file],select{background:#fff;border:1px solid var(--line);border-radius:8px;color:var(--ink);padding:9px 12px;font-size:13.5px;outline:none;font-family:inherit}
input[type=text]:focus{border-color:var(--blue)}
button{background:var(--blue);border:none;border-radius:8px;color:#fff;padding:9px 18px;font-size:13.5px;cursor:pointer}
button:hover{filter:brightness(1.12)}
button:disabled{background:#9db4e8;cursor:not-allowed}
button.ghost{background:#fff;color:var(--blue-d);border:1px solid var(--line)}
button.danger{background:transparent;border:1px solid var(--bad);color:var(--bad);padding:4px 10px;font-size:12px}
button.mini{padding:6px 12px;font-size:12.5px}
.chip{display:inline-block;border:1px solid var(--line);border-radius:8px;padding:7px 16px;font-size:12.5px;cursor:pointer;background:#fff;color:var(--ink);text-decoration:none}
.chip.on{background:var(--blue-l);border-color:var(--blue);color:var(--blue-d);font-weight:700}
.status{display:flex;align-items:center;gap:14px;flex-wrap:wrap;font-size:13.5px}
.dot{width:10px;height:10px;border-radius:50%;background:#9aa8c7;display:inline-block}
.dot.run{background:var(--ok);box-shadow:0 0 0 3px rgba(47,133,90,.15);animation:pulse 1.2s infinite}
.dot.bad{background:var(--bad)}
@keyframes pulse{50%{opacity:.4}}
.pbar{height:10px;border-radius:5px;background:#edf1f9;margin:10px 0;overflow:hidden}
.pbar i{display:block;height:100%;background:linear-gradient(90deg,#36c98e,#12b76a);width:0;transition:width .5s}
.scorebar{display:inline-block;height:6px;border-radius:3px;background:var(--ok);vertical-align:middle;margin-left:8px}
.hit{border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin-top:10px;background:var(--code)}
.hit .src{color:var(--mut);font-size:12px;margin-top:6px;word-break:break-all}
.hit .ct{margin-top:8px;line-height:1.7;white-space:pre-wrap;color:#41546f}
.msg{padding:10px 14px;border-radius:8px;margin-top:12px;font-size:13px;display:none}
.msg.ok{display:block;background:rgba(47,133,90,.08);color:var(--ok);border:1px solid rgba(47,133,90,.45)}
.msg.busy{display:block;background:rgba(30,90,168,.08);color:var(--blue);border:1px solid rgba(30,90,168,.45)}
.msg.bad{display:block;background:rgba(197,48,48,.06);color:var(--bad);border:1px solid rgba(197,48,48,.4)}
.hint{color:var(--mut);font-size:11.5px;margin-top:8px;line-height:1.7}
/* 智能对话页：ChatUI iframe + 知识库检索侧板（外层框架注入，不进 ChatUI 内部 DOM） */
.console-wrap{display:flex;height:calc(100vh - 160px);min-height:420px}
.console-wrap iframe{flex:1;border:none;background:#fff}
.kbd{width:420px;min-width:240px;max-width:720px;flex:none;border-left:1px solid var(--line);
  background:var(--card);display:flex;flex-direction:column;padding:12px;overflow-y:auto}
/* ---- v3.55 可拖拽分割线 ---- */
.kbd-resizer{width:6px;flex:none;cursor:col-resize;background:transparent;position:relative;
  margin-left:-3px;z-index:5;transition:background .15s}
.kbd-resizer::after{content:"";position:absolute;left:2px;top:0;bottom:0;width:2px;
  background:transparent;transition:background .15s}
.kbd-resizer:hover::after,.console-wrap.resizing .kbd-resizer::after{background:var(--blue)}
.kbd-resizer::before{content:"";position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);
  width:3px;height:34px;border-radius:2px;background:var(--line);opacity:0;transition:opacity .15s}
.kbd-resizer:hover::before{opacity:1}
/* 拖拽期间：iframe 会吞掉 mousemove，需临时禁用其指针事件 */
.console-wrap.resizing{cursor:col-resize}
.console-wrap.resizing iframe{pointer-events:none;user-select:none}
.console-wrap.resizing .kbd{user-select:none}
@media(max-width:1100px){.kbd{width:300px}}
.console-wrap.kbhide .kbd{display:none}
.kbd-head{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;font-size:13.5px}
.khit{border:1px solid var(--line);border-radius:8px;padding:8px 10px;margin-top:8px;background:var(--code);font-size:12px;line-height:1.6}
.khit .kt{color:var(--mut);font-size:11px;margin:4px 0}
.khit a{color:var(--blue);cursor:pointer}
.kb-fab{position:fixed;right:14px;bottom:14px;z-index:30;display:none}
/* ---- v3.55 产物面板 / 文档预览 ---- */
/* v3.55 part3：两行布局 —— 文件名独占首行，体积/时间移到次要行。
   避免窄侧板下体积+时间把文件名挤成 0 宽（实测 240px 时文件名整行消失）。 */
.art-item{display:grid;grid-template-columns:1fr auto auto;grid-template-areas:"name dl del" "meta dl del";
  column-gap:8px;row-gap:2px;align-items:center;padding:8px 10px;border:1px solid var(--line);
  border-radius:8px;margin-top:8px;background:var(--code);font-size:12px}
.art-item .an{grid-area:name;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
  color:var(--blue-d);font-weight:600}
.art-item .am{grid-area:meta;color:var(--mut);font-size:11px;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis}
.art-item a,.art-item button{grid-area:dl;font-size:11.5px;padding:3px 8px;white-space:nowrap}
.art-item a[data-del]{grid-area:del;color:#c53030}
.art-item:hover{background:var(--panel)}
.art-head{display:flex;align-items:center;gap:8px;margin-bottom:8px;font-size:13px}
.art-head .cnt{color:var(--mut);font-size:11.5px}
#docview{position:fixed;inset:0;background:rgba(15,23,42,.45);z-index:60;display:none;
  align-items:center;justify-content:center;padding:28px}
#docview.on{display:flex}
#docview .box{background:#fff;border-radius:10px;max-width:1000px;width:100%;max-height:88vh;
  display:flex;flex-direction:column;overflow:hidden;box-shadow:0 18px 48px rgba(0,0,0,.25)}
#docview .bh{display:flex;align-items:center;gap:10px;padding:12px 16px;border-bottom:1px solid var(--line)}
#docview .bh b{font-size:14px;color:var(--blue-d)}
#docview .bc{padding:14px 16px;overflow:auto;font-size:13px;line-height:1.75;white-space:pre-wrap;
  font-family:ui-monospace,Consolas,monospace;word-break:break-word}
#docview .bc h1,#docview .bc h2,#docview .bc h3{white-space:normal}
.dtabs{display:flex;gap:6px;margin-bottom:10px;border-bottom:1px solid var(--line);padding-bottom:6px}
.dtab{font-size:12px;padding:4px 9px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--mut)}
.dtab.on{background:var(--blue);color:#fff;border-color:var(--blue)}
@media(max-width:900px){.side{width:64px}.side nav a{font-size:12px;padding:9px 8px}.bname small{display:none}.bname{font-size:15px}}
"""

_NAV = [("home", "总览", "/"),
        ("ops", "部署与运维", "/ops"),
        ("testcenter", "测试中心", "/testcenter"),
        ("console", "智能对话", "/console"),
        ("kb", "知识库", "/kb"),
        ("obs", "观测分析", "/obs"),
        ("settings", "系统配置", "/settings")]

# 测试中心二级子菜单（v0.9 批次1：测试集管理独立成页）
_TEST_SUBNAV = [("testcenter", "测试向导", "/testcenter"),
                ("testsets", "测试集管理", "/testsets"),
                ("tb2suite", "权威套件", "/tb2suite")]

# 部署与运维二级子菜单（v3.8：集群伸缩独立成页，与部署/重置分区）
_OPS_SUBNAV = [("ops", "部署与运维", "/ops"),
               ("scale", "集群伸缩", "/cluster-scale")]

# 系统配置二级子菜单（v3.8：技能管理 / 用户管理独立成页）
_SET_SUBNAV = [("settings", "模型接入", "/settings"),
               ("skills", "技能管理", "/skills"),
               ("users", "用户管理", "/users")]

# 菜单图标（16×16 stroke SVG；折叠态仅显示图标，hover 浮出 tooltip）
_ICON_SVG = {
    "home": '<svg width="18" height="18" viewBox="0 0 16 16" fill="none"><rect x="1.5" y="1.5" width="5.4" height="5.4" rx="1.2" stroke="currentColor" stroke-width="1.4"/><rect x="9.1" y="1.5" width="5.4" height="5.4" rx="1.2" stroke="currentColor" stroke-width="1.4"/><rect x="1.5" y="9.1" width="5.4" height="5.4" rx="1.2" stroke="currentColor" stroke-width="1.4"/><rect x="9.1" y="9.1" width="5.4" height="5.4" rx="2.7" stroke="currentColor" stroke-width="1.4"/></svg>',
    "ops": '<svg width="18" height="18" viewBox="0 0 16 16" fill="none"><rect x="1.5" y="2" width="13" height="4.6" rx="1.2" stroke="currentColor" stroke-width="1.4"/><rect x="1.5" y="9.4" width="13" height="4.6" rx="1.2" stroke="currentColor" stroke-width="1.4"/><circle cx="4.4" cy="4.3" r="1" fill="currentColor"/><circle cx="4.4" cy="11.7" r="1" fill="currentColor"/></svg>',
    "testcenter": '<svg width="18" height="18" viewBox="0 0 16 16" fill="none"><path d="M6 1.8h4M7 2v4.2L2.8 12a2 2 0 0 0 1.7 3h7a2 2 0 0 0 1.7-3L9 6.2V2" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/><path d="M4.6 10.5h6.8" stroke="currentColor" stroke-width="1.4"/></svg>',
    "console": '<svg width="18" height="18" viewBox="0 0 16 16" fill="none"><path d="M14 7.6c0 3-2.7 5.4-6 5.4-.8 0-1.6-.14-2.3-.4L2 13.5l1-3.1C2.4 9.5 2 8.6 2 7.6 2 4.6 4.7 2.2 8 2.2s6 2.4 6 5.4Z" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/><path d="M5.2 7.6h.01M8 7.6h.01M10.8 7.6h.01" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/></svg>',
    "kb": '<svg width="18" height="18" viewBox="0 0 16 16" fill="none"><path d="M2.2 3A1.5 1.5 0 0 1 3.7 1.5h9.1v11.6H3.7A1.5 1.5 0 0 0 2.2 14.5V3Z" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/><path d="M2.2 13a1.5 1.5 0 0 1 1.5-1.5h9.1v3H3.7A1.5 1.5 0 0 1 2.2 13Z" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/><path d="M5.5 4.6h4.6" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>',
    "obs": '<svg width="18" height="18" viewBox="0 0 16 16" fill="none"><path d="M1.5 8.5h3l1.8-4.6 2.9 8 1.7-4.6h3.6" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    "settings": '<svg width="18" height="18" viewBox="0 0 16 16" fill="none"><circle cx="8" cy="8" r="2.4" stroke="currentColor" stroke-width="1.4"/><path d="M8 1.6v1.8M8 12.6v1.8M14.4 8h-1.8M3.4 8H1.6M12.5 3.5l-1.3 1.3M4.8 11.2l-1.3 1.3M12.5 12.5l-1.3-1.3M4.8 4.8L3.5 3.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>',
}

_SIDE_JS = r"""
(function(){
  var side=document.getElementById('side'),btn=document.getElementById('sfold'),fi=btn.querySelector('.fi');
  var KEY='portal_side_min';
  function set(m){
    side.classList.toggle('min',m);
    fi.textContent=m?'\u00bb':'\u00ab';
    btn.title=m?'展开侧栏':'收起侧栏';
    try{localStorage.setItem(KEY,m?'1':'0')}catch(e){}
  }
  var min=false;
  try{min=localStorage.getItem(KEY)==='1'}catch(e){}
  if(document.body.dataset.automin==='1')min=true;
  set(min);
  btn.addEventListener('click',function(){set(!side.classList.contains('min'))});
})();
"""

_SHELL = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
__I18NHEAD__
<title>AgentStackDyno __TITLE__</title>
<style>__CSS__</style></head><body__AUTOMIN__>
<header class="banner">
  <a class="blogo" href="/">
    <span class="bmark"><svg width="20" height="20" viewBox="0 0 20 20" fill="none" aria-hidden="true"><path d="M10 1.8 17 6v8l-7 4.2L3 14V6l7-4.2Z" stroke="#fff" stroke-width="1.6" fill="rgba(255,255,255,.15)"/><circle cx="10" cy="10" r="2.3" fill="#fff"/><path d="M10 7.7V3.4M12.2 11.1l3.5 2.1M7.8 11.1l-3.5 2.1" stroke="#fff" stroke-width="1.1" opacity=".75"/></svg></span>
    <span class="bname">AgentStackDyno<small>AGENT OPS PORTAL · 四节点分离部署</small></span>
  </a>
  <span class="bsp"></span>
  <span class="buser" id="buser" style="position:relative">
    <a href="#" id="buserName" onclick="return toggleUserMenu()" title="账号"
       style="font-size:12.5px;color:#1b2a4a;text-decoration:none;border:1px solid #d9e2ec;border-radius:14px;padding:2px 10px;background:#fff">◉ 账号</a>
    <span id="userMenu" style="display:none;position:absolute;right:0;top:26px;background:#fff;border:1px solid #d9e2ec;border-radius:10px;box-shadow:0 6px 20px rgba(27,42,74,.14);min-width:170px;z-index:60;padding:6px 0">
      <span style="display:block;padding:8px 14px;border-bottom:1px solid #eef2f8">
        <b id="umName" style="font-size:13.5px;color:#1b2a4a">—</b><br>
        <small id="umRole" style="color:#68789b;font-size:12px">—</small>
      </span>
      <a href="/users" style="display:block;padding:8px 14px;font-size:13px;color:#1b2a4a;text-decoration:none">用户管理</a>
      <a href="/logout" style="display:block;padding:8px 14px;font-size:13px;color:#b33;text-decoration:none">退出登录</a>
    </span>
  </span>
  __LANGBTN__
  <a class="bhelp" id="bhelp" href="#" title="打开用户手册"><svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
    <circle cx="12" cy="12" r="9.2" stroke="currentColor" stroke-width="1.7"/>
    <path d="M9.5 9.3a2.6 2.6 0 1 1 3.4 2.5c-.7.2-1 .8-1 1.5v.6" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/>
    <circle cx="12" cy="17.1" r="1.05" fill="currentColor"/></svg>帮助</a>
  <span class="bver">__RELVER__</span>
</header>
<script>
/* v3.8：右上角账号菜单 */
(async () => {
  try {
    const r = await (await fetch("/api/me")).json();
    if (!r.ok) return;
    const el = document.getElementById("buserName");
    if (el) el.textContent = "◉ " + r.username;
    const n = document.getElementById("umName"); if (n) n.textContent = r.username;
    const ro = document.getElementById("umRole");
    if (ro) ro.textContent = ({admin: "管理员", taskrun: "测试执行"}[r.role]) || (r.role || "用户");
  } catch (e) {}
})();
function toggleUserMenu() {
  const m = document.getElementById("userMenu");
  if (m) m.style.display = (m.style.display === "none") ? "block" : "none";
  return false;
}
document.addEventListener("click", (ev) => {
  const m = document.getElementById("userMenu");
  const b = document.getElementById("buser");
  if (m && b && !b.contains(ev.target)) m.style.display = "none";
});
</script>
<div class="mmask" id="mmask"></div>
<aside class="mdraw" id="mdraw" aria-label="用户手册">
  <div class="mhead">
    <span class="mt">用户手册</span>
    <button class="mx" id="mclose" type="button" title="关闭">&times;</button>
  </div>
  <div class="mbody" id="mbody"><div class="mempty">加载中…</div></div>
</aside>
<div class="layout">
<aside class="side" id="side">
  <button class="sfold" id="sfold" type="button" aria-label="收起/展开侧栏"><span class="fi">&laquo;</span><span class="fm">收起</span></button>
  <nav>__NAV__</nav>
</aside>
<main class="main">__BODY__<footer class="foot">AgentStackDyno __RELVER__ · 数据来源：Prometheus + 服务健康探测 · 刷新间隔 15s</footer></main>
</div>
<script>__SIDEJS__</script>
<script>
/* v3.55：用户手册集成 —— 顶栏「帮助」按钮 + 右侧抽屉 */
(function(){
  var btn=document.getElementById('bhelp'),drawer=document.getElementById('mdraw'),
      mask=document.getElementById('mmask'),body=document.getElementById('mbody'),
      close=document.getElementById('mclose');
  if(!btn||!drawer) return;
  var loaded=false;
  function open(){
    drawer.classList.add('on'); mask.classList.add('on');
    if(!loaded){ body.innerHTML='<div class="mempty">加载中…</div>';
      fetch('/api/manual/list').then(function(r){return r.json();}).then(function(d){
        loaded=true; render(d); }).catch(function(e){ body.innerHTML='<div class="mempty">手册加载失败：'+esc(e)+'</div>'; });
    }
  }
  function shut(){ drawer.classList.remove('on'); mask.classList.remove('on'); }
  function esc(s){ var d=document.createElement('div'); d.textContent=s==null?'':String(s); return d.innerHTML; }
  // 逐段编码并保留斜杠：encodeURIComponent 会把 '/' 编成 %2F，
  // 服务端拿到的路径无法对应真实文件 → 404（实测：编码后全部条目打不开）。
  function encPath(p){ return String(p||'').split('/').map(encodeURIComponent).join('/'); }
  function render(d){
    if(!d||!d.groups||!d.groups.length){ body.innerHTML='<div class="mempty">暂无手册内容</div>'; return; }
    var h='';
    d.groups.forEach(function(g){
      h+='<div class="mgroup"><h4>'+esc(g.title)+'</h4>';
      (g.items||[]).forEach(function(it){
        h+='<a class="mlink" href="/manual/'+encPath(it.path)+'" target="_blank" rel="noopener">'
          + esc(it.title)+(it.desc?'<span class="mk">'+esc(it.desc)+'</span>':'')+'</a>';
      });
      h+='</div>';
    });
    /* v4.35：英文态整站入口指向 manual/en（目录由 /api/manual/list 按 cookie 语言返回） */
    var _en=(document.documentElement.lang==='en');
    h+='<a class="mlink" href="/manual/'+(_en?'en/':'')+'index.html" target="_blank" rel="noopener">打开完整手册站点<span class="mk">在新标签页中浏览全部章节</span></a>';
    body.innerHTML=h;
  }
  btn.addEventListener('click',function(e){ e.preventDefault(); open(); });
  if(mask) mask.addEventListener('click',shut);
  if(close) close.addEventListener('click',shut);
  document.addEventListener('keydown',function(e){ if(e.key==='Escape') shut(); });
  /* 语言切换后目录要重新拉（标题与路径都随语言变） */
  document.addEventListener('asd:lang',function(){ loaded=false; if(drawer.classList.contains('on')){ body.innerHTML='<div class="mempty">加载中…</div>'; open(); } });
})();
</script>
__I18NJS__
</body></html>"""


def _page_shell(title, active, body):
    """统一页面壳：banner + 可折叠侧栏（active 高亮；智能对话页自动折叠）+ 版本单点。

    测试中心为一级组项，下挂二级子菜单（测试向导 / 测试集管理，v0.9 批次1）。
    v4.35：注入双语引擎与右上角语言切换（语言状态由 cookie ui_lang 决定，服务端不参与）。
    """
    parts = []
    for k, t, u in _NAV:
        parts.append('<a href="%s"%s data-tip="%s"><span class="ic">%s</span><span class="txt">%s</span></a>'
                     % (u, ' class="on"' if k == active else "", _esc(t), _ICON_SVG[k], _esc(t)))
        if k == "testcenter":
            for sk, st, su in _TEST_SUBNAV:
                cls = ' class="subnav on"' if sk == active else ' class="subnav"'
                parts.append('<a href="%s"%s>%s</a>' % (su, cls, _esc(st)))
        if k == "ops":
            for sk, st, su in _OPS_SUBNAV:
                cls = ' class="subnav on"' if sk == active else ' class="subnav"'
                parts.append('<a href="%s"%s>%s</a>' % (su, cls, _esc(st)))
        if k == "settings":
            for sk, st, su in _SET_SUBNAV:
                cls = ' class="subnav on"' if sk == active else ' class="subnav"'
                parts.append('<a href="%s"%s>%s</a>' % (su, cls, _esc(st)))
    nav = "".join(parts)
    automin = ' data-automin="1"' if active == "console" else ""
    return (_SHELL.replace("__CSS__", PORTAL_CSS)
                  .replace("__SIDEJS__", _SIDE_JS)
                  .replace("__AUTOMIN__", automin)
                  .replace("__I18NHEAD__", _I18N_BOOT)
                  .replace("__LANGBTN__", _I18N_BTN)
                  .replace("__I18NJS__", _I18N_JS)
                  .replace("__NAV__", nav)
                  .replace("__TITLE__", _esc(title))
                  .replace("__RELVER__", _esc(RELEASE_VERSION))
                  .replace("__BODY__", body))


# ---------------- 知识库管理页（v3.4-T3 重排：统计卡 + 对话联动 + 检索 / 文档库 / 上传） ----------------
KB_PY = "/opt/agentstack/knowledge/venv/bin/python"
KB_CTL = "/opt/agentstack/knowledge/kbctl.py"
KB_CORPUS = "/opt/agentstack/knowledge/corpus"
KB_OK = os.path.isfile(KB_PY) and os.path.isfile(KB_CTL)


def _kb_ctl(args, timeout=300):
    """调用 kbctl（venv 隔离环境），返回 (returncode, stdout, stderr)。
    组件缺失/异常时兜底返回非零，保证 /api/kb/* 始终有 JSON 响应。"""
    try:
        p = subprocess.run([KB_PY, KB_CTL] + args, capture_output=True,
                           text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except Exception as e:
        return 1, "", "kbctl 调用失败: %s" % str(e)[:160]


KB_DOWN_BODY = r"""
<div class="wrap">
  <div class="pagehead"><h2>知识库</h2></div>
  <div class="panel" style="line-height:2">
    <b>知识库组件未安装。</b><br>
    当前环境未部署 knowledge 组件（全新环境或部署时未纳管）。<br>
    可在部署向导（见 <a href="/ops">部署与运维</a> 页外跳 :8300）重新生成计划并安装 knowledge 组件后，刷新本页。
  </div>
</div>"""
KB_DOWN_HTML = _page_shell("知识库", "kb", KB_DOWN_BODY)

KB_BODY = r"""
<div class="wrap">
  <div class="pagehead"><h2>知识库</h2><span class="sub">摄取 / 检索 · 数据面 kbdb（agent-pg pgvector）</span>
    <a class="chip" href="/console" style="margin-left:auto">打开智能对话，边聊边检索 ↗</a></div>
  <div class="grid kpis">
    <div class="kpi"><b id="stDocs">—</b><small>文档数</small></div>
    <div class="kpi"><b id="stChunks">—</b><small>语料分块总数</small></div>
    <div class="kpi"><b style="font-size:15px;line-height:2.1">kbdb · pgvector</b><small>向量 512 维 · HNSW m=16（agent-pg）</small></div>
    <div class="kpi"><b style="font-size:15px;line-height:2.1">bge-small-zh</b><small>Embedding · gateway :8081</small></div>
  </div>
  <h2 class="sect">语义检索测试</h2>
  <div class="panel">
    <div class="row">
      <input type="text" id="q" placeholder="输入问题，例如：deployctl 有哪些核心原则？" style="flex:1;min-width:300px">
      <select id="k"><option>3</option><option selected>5</option><option>8</option></select>
      <button onclick="doSearch()">检索</button>
    </div>
    <div id="sout"></div>
  </div>
  <h2 class="sect">文档库</h2>
  <div class="panel" style="padding:0;overflow:hidden">
    <table id="tbl"><thead><tr><th>ID</th><th>文件</th><th>标题</th><th>块数</th><th>入库时间</th><th>操作</th></tr></thead><tbody></tbody></table>
    <div id="kbPager"></div>
  </div>
  <h2 class="sect">上传文档（md / txt / pdf / docx / pptx）</h2>
  <div class="panel">
    <div class="row">
      <input type="file" id="files" multiple>
      <button onclick="doUpload()">摄取入库</button>
      <span class="mut">同名文件内容未变时自动跳过（sha256 幂等）</span>
    </div>
    <div class="msg" id="msg"></div>
  </div>
</div>
<div id="docview" onclick="if(event.target===this)closeDocView()"></div>
<script>
"use strict";
const $=id=>document.getElementById(id);
const esc=s=>(s||"").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");
document.addEventListener("keydown",e=>{ if(e.key==="Escape") closeDocView(); });
/* ---- 知识库文档列表分页（本页独立作用域，轻量实现） ---- */
let KBPAGE=1,KBSIZE=20;
function kbPager(total,onGo){
  const pages=Math.max(1,Math.ceil(total/KBSIZE));
  if(KBPAGE>pages) KBPAGE=pages; if(KBPAGE<1) KBPAGE=1;
  const from=total?(KBPAGE-1)*KBSIZE+1:0,to=Math.min(total,KBPAGE*KBSIZE);
  let b="";
  const mk=(p,l,d,c)=>`<button data-p="${p}" ${d?"disabled":""} class="${c?"pg-cur":""}">${l}</button>`;
  b+=mk(KBPAGE-1,"‹ 上一页",KBPAGE<=1,false);
  const win=[];
  for(let p=1;p<=pages;p++){if(p===1||p===pages||Math.abs(p-KBPAGE)<=2)win.push(p);}
  let last=0;
  for(const p of win){if(last&&p-last>1)b+='<span class="pg-gap">…</span>';b+=mk(p,String(p),false,p===KBPAGE);last=p;}
  b+=mk(KBPAGE+1,"下一页 ›",KBPAGE>=pages,false);
  const el=$("kbPager");if(!el)return;
  el.className="pager";
  el.innerHTML=`<span class="pg-info">共 ${total} 篇</span><span>第 ${from}-${to} 篇</span>`+
    `<span style="margin-left:auto">每页<select data-ksize>${[10,20,50,100].map(n=>`<option value="${n}" ${n===KBSIZE?"selected":""}>${n}</option>`).join("")}</select> 篇</span>`+b;
  el.querySelectorAll("button[data-p]").forEach(x=>{x.onclick=()=>{KBPAGE=Number(x.dataset.p);onGo();};});
  const sel=el.querySelector("select[data-ksize]");
  if(sel)sel.onchange=()=>{KBSIZE=Number(sel.value);KBPAGE=1;onGo();};
}
/* ---- end 分页 ---- */
function show(t,ok){const m=$("msg");m.className="msg "+(ok===1?"ok":ok===2?"busy":"bad");m.textContent=t;}
async function loadList(){
  const r=await fetch("/api/kb/list");const j=await r.json();
  const tb=$("tbl").tBodies[0];tb.innerHTML="";
  const docs=j.docs||[];
  $("stDocs").textContent=docs.length;
  $("stChunks").textContent=docs.reduce((a,d)=>a+(d.chunks||0),0);
  if(!docs.length){tb.innerHTML='<tr><td colspan="6" class="mut" style="text-align:center;padding:20px">知识库为空，请先上传文档</td></tr>';$("kbPager").innerHTML="";return;}
  kbPager(docs.length,loadList);
  const pages=Math.max(1,Math.ceil(docs.length/KBSIZE));
  if(KBPAGE>pages)KBPAGE=pages;if(KBPAGE<1)KBPAGE=1;
  docs.slice((KBPAGE-1)*KBSIZE,KBPAGE*KBSIZE).forEach(d=>{
    const tr=document.createElement("tr");
    tr.innerHTML=`<td>${d.doc_id}</td><td>${esc(d.source_path.split("/").pop())}</td>
      <td class="mut">${esc(d.title)}</td><td>${d.chunks}</td><td class="mut">${d.ingest_ts}</td>
      <td><button class="ghost" data-act="view">查看</button> <button class="danger" onclick="doDelete(this)">删除</button></td>`;
    tr.dataset.sp=d.source_path;tb.appendChild(tr);
  });
}
async function doSearch(){
  const q=$("q").value.trim();if(!q)return;
  $("sout").innerHTML='<div class="mut" style="margin-top:12px">检索中…</div>';
  const r=await fetch("/api/kb/search",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({query:q,k:+$("k").value})});
  const j=await r.json();
  if(!j.ok){$("sout").innerHTML=`<div class="msg bad">${esc(j.error||"检索失败")}</div>`;return;}
  const hits=j.hits||[];
  if(!hits.length){$("sout").innerHTML='<div class="msg bad">未找到相关内容（低于相关度阈值）。可换一种问法，或确认文档已入库。</div>';return;}
  $("sout").innerHTML=hits.map(h=>{
    const w=Math.max(20,Math.min(100,h.score*100));
    const m=h.meta||{};
    const loc=[m.heading?"章节「"+esc(m.heading)+"」":"",m.page?"第"+m.page+"页":"",m.slide?"幻灯片"+m.slide:""].filter(Boolean).join(" · ");
    return `<div class="hit"><b>相关度 ${h.score}</b><span class="scorebar" style="width:${w}px"></span>
      <div class="src">📄 ${esc(h.source_path.split("/").pop())} ｜ ${esc(h.title)} ｜ chunk#${h.chunk_index} ${loc}</div>
      <div class="ct">${esc(h.content)}</div></div>`;}).join("");
}
async function doUpload(){
  const fs=$("files").files;if(!fs.length){show("请先选择文件",0);return;}
  show(`摄取中（共 ${fs.length} 个文件）…`,2);
  try{
    for(const f of fs){
      const r=await fetch("/api/kb/ingest?name="+encodeURIComponent(f.name),{method:"POST",body:f});
      const j=await r.json();
      if(!j.ok){show(`「${f.name}」失败：${j.error||"未知错误"}`,0);return;}
      show(`「${f.name}」：${j.output}`,1);
    }
    $("files").value="";loadList();
  }catch(e){show("上传异常："+e,0);}
}
/* ---- v3.55 文档查看 ---- */
// 事件委托绑定「查看」按钮：行内 onclick 拼串会被多层引号/反斜杠转义破坏
// （实测生成 doView(' + esc(...) + ') 导致运行时 ReferenceError: d is not defined）。
document.addEventListener("click", e => {
  const btn = e.target.closest('button[data-act="view"]');
  if(!btn) return;
  const tr = btn.closest("tr");
  if(tr && tr.dataset.sp) doView(tr.dataset.sp);
});
const TEXT_EXT=[".md",".txt",".csv",".json",".log",".yaml",".yml"];
function closeDocView(){ const m=document.getElementById("docview"); if(m){m.className="";m.innerHTML="";} }
async function doView(sp){
  const ext=(sp.split(".").pop()||"").toLowerCase();
  if(!TEXT_EXT.includes("."+ext)){           // 二进制：新窗口内联打开（pdf/图片/office）
    window.open("/api/kb/doc?path="+encodeURIComponent(sp), "_blank"); return;
  }
  const r=await fetch("/api/kb/doc?path="+encodeURIComponent(sp));
  const j=await r.json();
  if(!j.ok){ alert("打开失败："+(j.error||"")); return; }
  const m=document.getElementById("docview");
  if(!m) return;
  m.className="on";
  m.innerHTML='<div class="box"><div class="bh"><b>'+esc(j.name)+'</b>'+
    '<span class="mut" style="font-size:12px">'+(j.text||"").length+' 字符</span>'+
    '<a class="ghost" style="margin-left:auto" href="/api/kb/doc?path='+encodeURIComponent(sp)+'" target="_blank">新窗口</a>'+
    '<button class="ghost" onclick="closeDocView()">关闭</button></div>'+
    '<div class="bc">'+esc(j.text||"")+'</div></div>';
}
async function doDelete(btn){
  const tr=btn.closest("tr"),sp=tr.dataset.sp;
  if(!confirm("删除文档及其全部分块？\n"+sp))return;
  const r=await fetch("/api/kb/delete",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({source_path:sp})});
  const j=await r.json();
  show(j.ok?"已删除":"删除失败",j.ok?1:0);loadList();
}
loadList();
</script>"""
KB_HTML = _page_shell("知识库", "kb", KB_BODY)


LANGFUSE_ORIGIN = _TOPO["langfuse"].rstrip("/")
LF_PORT_DISP = LANGFUSE_ORIGIN.rsplit(":", 1)[-1] if ":" in LANGFUSE_ORIGIN.rsplit("/", 1)[-1] else "3000"  # v3.55：展示端口随 cluster.json，不再写死 3000
LOCUST_URL = _TOPO["locust"].rstrip("/")
LLM_NAME = _TOPO["llm_name"]
LLM_HOST = _TOPO["llm_host"]
# Grafana 同构代理端口（auth.proxy 方案：转发时注入 X-WEBAUTH-USER，
# Grafana 自动以该身份建会话，免密码、会话不过期）。定义须在 SERVICES 之前。
GF_PROXY_PORT = int(os.environ.get("GF_PROXY_PORT", "3400"))
GF_ORIGIN = _TOPO["grafana_origin"].rstrip("/")
GF_PUBLIC = "http://%s:%s" % (SELF_IP, GF_PROXY_PORT)
# LiteLLM UI 同构代理端口（后端代填 form 登录，303 响应的会话 cookie 种给浏览器）。
# LiteLLM 在 orch 本机 :4000，代理端口用 4100。定义须在 SERVICES 之前。
LT_PROXY_PORT = int(os.environ.get("LT_PROXY_PORT", "4100"))
LT_PUBLIC = "http://%s:%s" % (SELF_IP, LT_PROXY_PORT)

# ---- v0.6 测试中心（能力栈 v2.7：一键跑测 + SSE 实时画布） ----
TASKRUN_DIR = "/opt/agentstack/tasks"
if TASKRUN_DIR not in sys.path:
    sys.path.insert(0, TASKRUN_DIR)
import taskrun  # noqa: E402  (v2.6 任务集 runner，stdlib-only)
_TC_LOCK = threading.Lock()      # 跑测互斥：同一时刻仅允许一个套件在跑（口径不互相污染）
_TC = {"status": "idle", "suite": None, "conc": 1, "started": 0,
       "pass": 0, "total": 0, "wall": 0, "report": None, "error": None}
_TC_EVENTS = []                  # 事件流：suite_start/task_start/task_done/suite_done/suite_error/monitor
_TC_GEN = 0                      # 跑测代际：每次发起新跑测 +1；SSE 流据此感知事件清空并重发快照（T4 修复）
_DR_LOCK = threading.Lock()      # 单题试跑互斥（批次3）：与套件跑测共用全局互斥口径
_DR = {"status": "idle"}         # idle|running|done|error；done 时含 judges/answer_head/tools/skills/计时

_ROLE_CN = {"orch": "编排节点", "data": "数据节点", "sandbox": "沙箱节点", "obs": "观测压测节点"}
_ROLE_COMP = {"orch": "LiteLLM :4000 · LangGraph :8000 · bge :8081 · node_exporter",
              "data": "PostgreSQL+pgvector :5432 · Redis :6379 · node_exporter",
              "sandbox": "sandbox-runner :8100 · 沙箱容器池 · node_exporter",
              "obs": "Langfuse :%s · Grafana :3300 · Prometheus :9090 · Locust :8089" % LF_PORT_DISP}


def _node_by_role(role):
    for n in _TOPO["nodes"]:
        if n.get("role") == role:
            return n
    return {"name": role, "ip": ""}


_N_ORCH = _node_by_role("orch")
_N_DATA = _node_by_role("data")
_N_SBX = _node_by_role("sandbox")
_N_OBS = _node_by_role("obs")

NODES = [{"name": n["name"], "ip": n["ip"], "role": n["role"],
          "role_cn": _ROLE_CN.get(n["role"], n["role"]), "comps": _ROLE_COMP.get(n["role"], "")}
         for n in _TOPO["nodes"]]
SERVICES = [
    {"key": "litellm",  "name": "LiteLLM 网关",     "node": _N_ORCH["name"],  "url": "http://%s:4000/health/liveliness" % SELF_IP, "link": "%s/lt-autologin" % LT_PUBLIC, "kind": "http"},
    {"key": "orch",     "name": "LangGraph 编排",   "node": _N_ORCH["name"],  "url": "http://127.0.0.1:8000/docs",                 "link": "http://%s:8200/console" % SELF_IP, "kind": "http"},
    {"key": "embed",    "name": "bge Embedding",    "node": _N_ORCH["name"],  "url": "http://127.0.0.1:8081/health",               "link": "", "kind": "http"},
    {"key": "pg",       "name": "PostgreSQL",       "node": _N_DATA["name"],  "url": "%s:5432" % _TOPO["data_ip"],                 "link": "", "kind": "tcp"},
    {"key": "redis",    "name": "Redis",            "node": _N_DATA["name"],  "url": "%s:6379" % _TOPO["data_ip"],                 "link": "", "kind": "tcp"},
    # v3.8：沙箱服务按节点多卡（水平扩展轴每个节点独立健康探针）
    *[{"key": "sandbox@%s" % n["ip"], "name": "沙箱 Runner（%s）" % n["name"],
       "node": n["name"], "url": "%s:8100" % n["ip"], "link": "", "kind": "tcp"}
      for n in NODES if n["role"] == "sandbox"],
    {"key": "langfuse", "name": "Langfuse 追踪",    "node": _N_OBS["name"],   "url": LANGFUSE_ORIGIN + "/",                        "link": "http://%s:8200/lf-autologin" % SELF_IP, "kind": "http"},
    {"key": "grafana",  "name": "Grafana 看板",     "node": _N_OBS["name"],   "url": GF_ORIGIN + "/api/health",                    "link": GF_PUBLIC, "kind": "http"},
    {"key": "prom",     "name": "Prometheus",       "node": _N_OBS["name"],   "url": PROM + "/-/healthy",                          "link": PROM, "kind": "http"},
    {"key": "locust",   "name": "Locust 压测",      "node": _N_OBS["name"],   "url": LOCUST_URL + "/",                             "link": LOCUST_URL, "kind": "http"},
]
ROLE_LINKS = [
    {"name": "Agent 控制台", "desc": "与多机 Agent 对话的统一入口", "url": "/console"},
    {"name": "Langfuse Dashboard", "desc": "调用链追踪 / 成本 / 延迟分析（SSO 免登录直达）", "url": "/lf-autologin", "go": "免登录直达"},
    {"name": "Grafana", "desc": "主机与业务指标可视化看板（代理认证免登录）", "url": GF_PUBLIC},
    {"name": "Prometheus", "desc": "指标原始数据与告警规则", "url": PROM},
    {"name": "Locust", "desc": "并发压测发起与实时 RPS 监控", "url": LOCUST_URL},
    {"name": "LiteLLM 网关", "desc": "模型路由与用量统计 UI（SSO 免登录直达）", "url": "%s/lt-autologin" % LT_PUBLIC},
]


TEST_BODY = r"""
<style>
.tc-tabs{display:flex;gap:8px;margin:0 0 16px}
.tc-tab{padding:9px 20px;border:1px solid var(--line);border-radius:8px;background:#fff;color:var(--mut);font-size:13.5px;font-weight:600;cursor:pointer}
.tc-tab.on{background:var(--blue);border-color:var(--blue);color:#fff}
.tc-pane[hidden]{display:none}
.sclist{display:flex;gap:12px;flex-wrap:wrap;margin:10px 0 4px}
.sccard{flex:1 1 240px;max-width:360px;border:1px solid var(--line);border-radius:10px;padding:12px 14px;cursor:pointer;background:#fff}
.sccard.on{border-color:var(--blue);box-shadow:0 0 0 2px rgba(30,90,168,.15)}
.sccard b{font-size:14px}
.sc-meta{color:var(--mut);font-size:12.5px;margin:6px 0}
.sc-det summary{cursor:pointer;color:var(--blue);font-size:12.5px}
.sc-det td{padding:2px 10px 2px 0;font-size:12.5px}
.wallbar{height:8px;background:#e8eef8;border-radius:4px;overflow:hidden;display:inline-block;vertical-align:middle;width:120px}
.wallbar i{display:block;height:100%;background:var(--blue)}
.cursum{display:flex;gap:26px;align-items:flex-start;flex-wrap:wrap;margin:8px 0 4px}
.curnum{font-size:32px;font-weight:700;color:var(--blue);line-height:1.1}
.curnum small{display:block;font-size:13px;color:var(--mut);font-weight:400;margin-top:4px}
</style>
<div class="wrap">
  <div class="pagehead"><h2>测试中心 · 测试向导</h2>
    <span class="mut" style="font-size:12.5px">全局互斥：同一时刻仅允许一个跑测，保证量化口径不互相污染</span>
    <a href="/testsets" style="margin-left:auto;font-size:13px;color:var(--blue);text-decoration:none">测试集管理 →</a>
  </div>
  <div class="tc-tabs">
    <button class="tc-tab on" data-t="start">① 发起跑测</button>
    <button class="tc-tab" data-t="run">② 运行监控</button>
    <button class="tc-tab" data-t="rep">③ 结果报告</button>
  </div>

  <div class="tc-pane" id="pane-start">
    <div class="panel">
      <h3>选择目标</h3>
      <div class="sclist" id="suiteCards"><span class="mut">加载套件…</span></div>
      <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-top:12px">
        <span class="mut">或指定任务ID</span>
        <input type="text" id="taskId" placeholder="如 LT-TOOL-01" size="12">
        <span class="mut">并发</span>
        <select id="conc"><option>1</option><option>2</option><option>4</option><option>8</option><option>16</option><option>32</option><option>64</option></select>
  <span class="mut" style="margin-left:8px">用户数</span>

  <select id="vusers" title="多用户执行：N 个 loadtest 账号走 Portal 全链路，每用户独立沙箱容器与工作区">
    <option value="1">1（单用户）</option><option value="2">2</option><option value="4">4</option>
    <option value="8">8</option><option value="12">12</option></select>
        <span class="mut">监控推送</span>
        <select id="pushMode">
          <option value="window">仅跑测窗口（推荐）</option>
          <option value="always">常驻监控流</option>
        </select>
        <button id="go">开始跑测</button>
      </div>
      <div class="hint">点击套件卡片查看任务构成与上次成绩；填写任务ID时以输入框为准。判分结果实时回流，报告落 reports/ 目录。</div>
    </div>
  </div>

  <div class="tc-pane" id="pane-run" hidden>
    <div class="panel">
      <h3>运行状态</h3>
      <div class="status">
        <span class="dot" id="stDot"></span><b id="stText">空闲</b>
        <span id="stSuite" class="mono" style="color:var(--mut)"></span>
        <span id="stCount" style="color:var(--mut)"></span>
        <span id="stWall" style="color:var(--mut)"></span>
      </div>
      <div class="pbar"><i id="pbarFill"></i></div>
      <table id="taskTbl"><thead><tr><th style="width:110px">任务</th><th style="width:190px">名称</th>
        <th style="width:70px">结果</th><th style="width:70px">耗时</th><th>判分明细</th></tr></thead>
        <tbody id="taskRows"><tr><td colspan="5" style="color:var(--mut)">尚无任务数据</td></tr></tbody></table>
    </div>
    <div class="panel">
      <h3>跑测窗口监控（四节点 CPU + Langfuse tokens）</h3>
      <div class="legend" id="monLegend"></div>
      <svg id="monChart" viewBox="0 0 680 180" style="width:100%;background:#fbfcff;border:1px solid var(--line);border-radius:8px"></svg>
      <div class="hint">CPU：Prometheus 30s 窗口实时采样（5s 一点，保留最近 60 点）· tokens：Langfuse 跑测起点累计（15s 刷新）· <span id="tokRead">tokens —</span></div>
    </div>
  </div>

  <div class="tc-pane" id="pane-rep" hidden>
    <div class="panel">
      <h3>本次结果</h3>
      <div class="cursum" id="curSummary"><span class="mut">尚未完成跑测；完成后此处展示通过率与各任务耗时分布。</span></div>
    </div>
    <div class="panel">
      <h3>历史趋势（最近 15 份报告）</h3>
      <svg id="trendChart" viewBox="0 0 680 170" style="width:100%;background:#fbfcff;border:1px solid var(--line);border-radius:8px"></svg>
      <div class="hint">绿线 = 通过率（0-100%）· 蓝虚线 = 墙钟耗时（按历史最大值归一）· 单任务报告也计入趋势。</div>
    </div>
    <div class="panel">
      <h3>报告中心（最近 30 份）</h3>
      <table><thead><tr><th style="width:210px">报告文件</th><th style="width:110px">套件</th>
        <th style="width:90px">结果</th><th style="width:90px">墙钟</th><th style="width:160px">时间</th><th>操作</th></tr></thead>
        <tbody id="repRows"><tr><td colspan="6" style="color:var(--mut)">加载中…</td></tr></tbody></table>
      <div id="repPager"></div>
      <div id="repDetail" style="margin-top:14px"></div>
    </div>
  </div>
</div>
<script>
/* ========== 通用分页组件 ========== */
const PG={};                       // PG[容器id] = {page, size}
const PG_DEF_SIZE=20;
function pgState(id,size){
  if(!PG[id]) PG[id]={page:1,size:size||PG_DEF_SIZE};
  return PG[id];
}
/** 渲染页码条；pages 总页数，cur 当前页 */
function renderPager(id,total,size,onGo){
  const st=pgState(id,size);
  const pages=Math.max(1,Math.ceil(total/st.size));
  if(st.page>pages) st.page=pages;
  if(st.page<1) st.page=1;
  const from=total?(st.page-1)*st.size+1:0;
  const to=Math.min(total,st.page*st.size);
  let btns="";
  const mk=(p,label,dis,cur)=>
    `<button data-pg="${p}" data-pgfor="${id}" ${dis?"disabled":""} class="${cur?"pg-cur":""}">${label}</button>`;
  btns+=mk(st.page-1,"‹ 上一页",st.page<=1,false);
  // 页码窗口：首页、末页恒显，当前页前后各 2 页
  const win=[];
  for(let p=1;p<=pages;p++){
    if(p===1||p===pages||Math.abs(p-st.page)<=2) win.push(p);
  }
  let last=0;
  for(const p of win){
    if(last&&p-last>1) btns+='<span class="pg-gap">…</span>';
    btns+=mk(p,String(p),false,p===st.page);
    last=p;
  }
  btns+=mk(st.page+1,"下一页 ›",st.page>=pages,false);
  const el=document.getElementById(id);
  if(!el) return;
  el.className="pager";
  el.innerHTML=
    `<span class="pg-info">共 ${total} 条</span>`+
    `<span>第 ${from}-${to} 条</span>`+
    `<span style="margin-left:auto">每页`+
    `<select class="pg-size" data-pgsize="${id}">`+
      [10,20,50,100].map(n=>`<option value="${n}" ${n===st.size?"selected":""}>${n}</option>`).join("")+
    `</select> 条</span>`+btns;
  el.querySelectorAll("button[data-pg]").forEach(b=>{
    b.onclick=()=>{ PG[id].page=Number(b.dataset.pg); onGo(); };
  });
  const sel=el.querySelector("select[data-pgsize]");
  if(sel) sel.onchange=()=>{ PG[id].size=Number(sel.value); PG[id].page=1; onGo(); };
}
/** 切片当前页数据 */
function pageSlice(arr,id,size){
  const st=pgState(id,size);
  const pages=Math.max(1,Math.ceil(arr.length/st.size));
  if(st.page>pages) st.page=pages;
  if(st.page<1) st.page=1;
  return arr.slice((st.page-1)*st.size, st.page*st.size);
}
/** 重置到第 1 页（筛选条件变化时用） */
function pgReset(id){ if(PG[id]) PG[id].page=1; }
/* ========== end 分页组件 ========== */

"use strict";
const $=id=>document.getElementById(id);
const NODES=__TOPO_NODES_JS__;
let suite="smoke", mon=[], es=null;

/* ---- Tab 切换 ---- */
function switchTab(t){
  document.querySelectorAll(".tc-tab").forEach(b=>b.classList.toggle("on",b.dataset.t===t));
  ["start","run","rep"].forEach(k=>{$("pane-"+k).hidden=(k!==t);});
}
document.querySelectorAll(".tc-tab").forEach(b=>b.onclick=()=>switchTab(b.dataset.t));

/* ---- 套件卡片（预览：任务数/类型/上次成绩/明细） ---- */
function fmtLast(l){return l?("上次 "+l.pass+"/"+l.total+" 通过"+(l.wall!=null?" · "+l.wall+"s":"")):"暂无历史";}
async function loadSuites(){
  try{
    const d=await (await fetch("/api/testrun/suites")).json();
    const box=$("suiteCards");
    if(d.error||!d.suites.length){box.innerHTML='<span class="mut">套件装载失败: '+(d.error||"无套件")+'</span>';return;}
    box.innerHTML=d.suites.map(s=>{
      const types=Object.entries(s.types||{}).map(([k,v])=>k+"×"+v).join(" ")||"—";
      const rows=(s.tasks||[]).map(t=>`<tr><td class="mono">${t.id}</td><td>${t.name}</td><td class="mut">${t.type}</td></tr>`).join("");
      return `<div class="sccard ${suite===s.id?"on":""}" data-s="${s.id}">
        <b>${s.id}</b>${s.name&&s.name!==s.id?` <span class="mut">${s.name}</span>`:""}
        <div class="sc-meta">${s.n_tasks} 个任务 · ${types} · ${fmtLast(s.last)}</div>
        <details class="sc-det"><summary>任务明细</summary><table>${rows}</table></details>
      </div>`;}).join("");
    box.querySelectorAll(".sccard").forEach(c=>c.onclick=()=>{
      box.querySelectorAll(".sccard").forEach(x=>x.classList.remove("on"));
      c.classList.add("on"); suite=c.dataset.s; $("taskId").value="";
    });
  }catch(e){ $("suiteCards").innerHTML='<span class="mut">加载失败: '+e+'</span>'; }
}
$("taskId").addEventListener("input",()=>{ if($("taskId").value.trim()){
  document.querySelectorAll(".sccard").forEach(x=>x.classList.remove("on")); suite=$("taskId").value.trim();}});

/* ---- 发起跑测（含清空上一轮状态 + 忙碌入队） ---- */
let queued=null;
function resetRunTab(){
  $("taskRows").innerHTML='<tr><td colspan="5" style="color:var(--mut)">等待任务下发…</td></tr>';
  $("stDot").className="dot"; $("stText").textContent="准备中";
  $("stSuite").textContent=""; $("stCount").textContent=""; $("stWall").textContent="";
  $("pbarFill").style.width="0%";
  mon=[]; $("monChart").innerHTML=""; $("tokRead").textContent="tokens —";
  $("curSummary").innerHTML='<span class="mut">跑测进行中，完成后此处展示结果。</span>';
}
function renderQueued(){
  if(!queued) return;
  $("stDot").className="dot"; $("stText").textContent="已排队";
  $("stSuite").textContent="目标 "+queued.target+" · 并发 "+queued.conc+" · 用户 "+(queued.vusers||1);
  $("stCount").textContent="等当前跑测结束后自动开始";
}
async function tryStartQueued(){
  if(!queued) return;
  const q=queued; queued=null;
  const r=await fetch("/api/testrun/start",{method:"POST",
    headers:{"Content-Type":"application/json"},body:JSON.stringify(q)});
  const d=await r.json();
  if(d.ok){ resetRunTab(); switchTab("run"); connect(); } /* T4: 重连 SSE，规避上轮流已关闭/游标失效 */
  else { queued=q; renderQueued(); alert("队列任务自动开始失败: "+(d.error||"")); }
}
$("go").onclick=async()=>{
  const t=$("taskId").value.trim()||suite;
  const req={target:t,conc:+$("conc").value,vusers:+($("vusers")?.value||1)};
  const r=await fetch("/api/testrun/start",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify(req)});
  const d=await r.json();
  if(d.ok){ queued=null; resetRunTab(); switchTab("run"); connect(); } /* T4: 每次发起都重建 SSE（window 模式跑完会被服务端关流） */
  else if((d.error||"").indexOf("已有跑测")>=0){
    if(confirm("已有跑测进行中，是否加入队列？当前跑测结束后将自动开始 "+t+"。")){
      queued=req; renderQueued(); switchTab("run");
    }
  }
  else alert("无法开始: "+(d.error||r.status));
};

/* ---- 状态渲染 ---- */
function stChip(s){
  const dot=$("stDot"),txt=$("stText");
  if(s==="running"||s==="starting"){dot.className="dot run";txt.textContent="跑测中";}
  else if(s==="done"){dot.className="dot";txt.textContent="已完成";}
  else if(s==="error"){dot.className="dot bad";txt.textContent="异常";}
  else{dot.className="dot";txt.textContent="空闲";}
}
function renderState(st){
  stChip(st.status);
  $("stSuite").textContent=st.suite?("目标 "+st.suite+" · 并发 "+st.conc+" · 用户 "+(st.vusers||1)):"";
  $("stCount").textContent=st.total?(st.pass+" / "+st.total+" 通过"):"";
  $("stCount").dataset.total=st.total||0;
  $("stWall").textContent=st.wall?("墙钟 "+st.wall+"s"):"";
  $("pbarFill").style.width=(st.total?Math.round(100*(st.status==="done"?st.total:countDone())/st.total):0)+"%";
}
const countDone=()=>document.querySelectorAll("#taskRows tr[data-done]").length;

/* ---- 事件渲染 ---- */
function addTaskRow(ev){
  const tb=$("taskRows");
  if(tb.querySelector("td[colspan]")) tb.innerHTML="";
  const tr=document.createElement("tr"); tr.dataset.done="1";
  const j=(ev.judges||[]).map(j=>`<div class="jline">${j.pass?"<b style='color:#0e9355'>✓</b>":(j.soft?"⚠":"<b style='color:#c62a2f'>✗</b>")} ${j.kind}: ${j.detail}</div>`).join("")
    +(ev.error?`<div class="jline" style="color:#c62a2f">✗ error: ${ev.error}</div>`:"");
  tr.innerHTML=`<td class="mono">${ev.id||""}</td><td>${ev.name||""}</td>
    <td><span class="tag ${ev.passed?"p":"f"}">${ev.passed?"PASS":"FAIL"}</span></td>
    <td>${ev.wall!=null?ev.wall+"s":""}</td><td>${j||"—"}</td>`;
  tb.appendChild(tr);
}
function renderSuiteStart(ev){
  $("taskRows").innerHTML="";
  $("stCount").dataset.total=ev.total;
  $("stDot").className="dot run"; $("stText").textContent="跑测中";
  $("stSuite").textContent=(ev.label||ev.suite)?("目标 "+(ev.label||ev.suite)):"";
  $("curSummary").innerHTML='<span class="mut">跑测进行中，完成后此处展示结果。</span>';
}
function afterSuiteDone(){
  buildCurSummary(); loadTrend(); loadReports();
}

/* ---- 本次结果（由任务表聚合，避免事件重放重复累计） ---- */
function buildCurSummary(){
  const rows=[...document.querySelectorAll("#taskRows tr[data-done]")];
  if(!rows.length) return;
  let pass=0; const walls=[];
  rows.forEach(tr=>{
    const tag=tr.querySelector(".tag");
    const ok=!!(tag&&tag.classList.contains("p"));
    if(ok) pass++;
    walls.push({id:tr.children[0].textContent,name:tr.children[1].textContent,ok:ok,
                wall:parseInt(tr.children[3].textContent)||0});
  });
  const total=rows.length, pct=Math.round(100*pass/total);
  const maxW=Math.max(1,...walls.map(w=>w.wall));
  $("curSummary").innerHTML=`<div class="curnum">${pct}%<small>通过（${pass}/${total}）</small></div>
    <table style="flex:1 1 380px"><tbody>`+walls.map(w=>`<tr>
      <td class="mono" style="width:110px">${w.id}</td><td style="width:190px">${w.name}</td>
      <td style="width:70px"><span class="tag ${w.ok?"p":"f"}">${w.ok?"PASS":"FAIL"}</span></td>
      <td style="width:90px">${w.wall}s</td>
      <td><span class="wallbar"><i style="width:${Math.round(100*w.wall/maxW)}%"></i></span></td>
    </tr>`).join("")+`</tbody></table>`;
}

/* ---- 历史趋势 ---- */
async function loadTrend(){
  try{
    const d=await (await fetch("/api/testrun/trend")).json();
    const pts=d.points||[];
    if(!pts.length){$("trendChart").innerHTML='<text x="12" y="90" font-size="12" fill="#8a97b3">暂无历史报告</text>';return;}
    const W=680,H=170,P=26,n=pts.length;
    const X=i=>P+i*((W-2*P)/Math.max(n-1,1));
    const Yp=v=>10+(H-42)*(1-v/100);
    const maxW=Math.max(1,...pts.map(p=>p.wall||0));
    const Yw=v=>10+(H-42)*(1-(v||0)/maxW);
    let svg=`<line x1="${P}" y1="${Yp(0)}" x2="${W-P}" y2="${Yp(0)}" stroke="#e3e9f5"/>
             <line x1="${P}" y1="${Yp(50)}" x2="${W-P}" y2="${Yp(50)}" stroke="#eef2fa"/>
             <line x1="${P}" y1="${Yp(100)}" x2="${W-P}" y2="${Yp(100)}" stroke="#e3e9f5"/>
             <text x="4" y="${Yp(100)+4}" font-size="10" fill="#68789b">100%</text>
             <text x="4" y="${Yp(0)+4}" font-size="10" fill="#68789b">0%</text>`;
    const pp=pts.map((p,i)=>X(i).toFixed(1)+","+Yp(100*(p.total?p.pass/p.total:0)).toFixed(1)).join(" ");
    const ww=pts.map((p,i)=>X(i).toFixed(1)+","+Yw(p.wall).toFixed(1)).join(" ");
    svg+=`<polyline points="${ww}" fill="none" stroke="#1e5aa8" stroke-width="1.6" stroke-dasharray="4 3"/>`;
    svg+=`<polyline points="${pp}" fill="none" stroke="#0e9355" stroke-width="2"/>`;
    pts.forEach((p,i)=>{
      svg+=`<circle cx="${X(i).toFixed(1)}" cy="${Yp(100*(p.total?p.pass/p.total:0)).toFixed(1)}" r="2.6" fill="#0e9355"/>`;
      const lab=((p.suite||p.file||"")+"").replace(".json","");
      if(n<=10||i%2===0) svg+=`<text x="${X(i).toFixed(1)}" y="${H-6}" font-size="9" fill="#8a97b3" text-anchor="middle">${lab.slice(0,14)}</text>`;
    });
    svg+=`<text x="${W-P}" y="14" font-size="10" fill="#0e9355" text-anchor="end">— 通过率%</text>
          <text x="${W-P}" y="26" font-size="10" fill="#1e5aa8" text-anchor="end">-- 墙钟s(归一)</text>`;
    $("trendChart").innerHTML=svg;
  }catch(e){}
}

/* ---- 监控画布 ---- */
function pushMon(m){
  mon.push(m); if(mon.length>60) mon.shift();
  const W=680,H=180,P=8,n=60;
  let svg=`<line x1="0" y1="${H-20}" x2="${W}" y2="${H-20}" stroke="#e3e9f5"/>
           <line x1="0" y1="${(H-20)/2}" x2="${W}" y2="${(H-20)/2}" stroke="#eef2fa"/>
           <text x="4" y="12" font-size="10" fill="#68789b">100%</text>`;
  const X=i=>P+i*((W-2*P)/(n-1)), Y=v=>(H-20)-(H-20)*Math.min(v,100)/100;
  for(const [ip,[nm,cl]] of Object.entries(NODES)){
    const pts=[];
    mon.forEach((m,i)=>{ const v=(m.cpu||{})[ip]; if(v!=null) pts.push(X(i).toFixed(1)+","+Y(v).toFixed(1)); });
    if(pts.length>1) svg+=`<polyline points="${pts.join(" ")}" fill="none" stroke="${cl}" stroke-width="1.6"/>`;
  }
  svg+=`<text x="${W-4}" y="${H-6}" font-size="10" fill="#68789b" text-anchor="end">最近 ${mon.length*5}s</text>`;
  $("monChart").innerHTML=svg;
  if(m.tokens!=null) $("tokRead").textContent="tokens "+m.tokens.toLocaleString();
}

/* ---- SSE ---- */
function connect(){
  if(es) es.close();
  es=new EventSource("/api/testrun/stream?mode="+$("pushMode").value);
  es.onmessage=e=>{
    const d=JSON.parse(e.data);
    if(d.type==="snapshot"){
      renderState(d.state);
      if(d.state.running) switchTab("run");
      if(!d.state.running&&d.state.status==="idle") $("taskRows").innerHTML='<tr><td colspan="5" style="color:var(--mut)">尚无任务数据</td></tr>';
      d.events.forEach(ev=>{
        if(ev.type==="suite_start") renderSuiteStart(ev);
        else if(ev.type==="task_done") addTaskRow(ev);
        else if(ev.type==="suite_done"){} /* 重放不重复处理 */
      });
      if(d.state.status==="done"){ afterSuiteDone(); }
    }
    else if(d.type==="task_done") addTaskRow(d);
    else if(d.type==="suite_start") renderSuiteStart(d);
    else if(d.type==="suite_done"){
      $("stText").textContent="已完成"; $("stDot").className="dot";
      $("stCount").textContent=d.pass+" / "+d.total+" 通过";
      $("stWall").textContent="墙钟 "+d.wall+"s";
      $("pbarFill").style.width="100%";
      afterSuiteDone();
      if(queued){ setTimeout(tryStartQueued,1500); }
      else { switchTab("rep"); }
    }
    else if(d.type==="suite_error"){ switchTab("run"); $("stDot").className="dot bad"; $("stText").textContent="异常: "+d.error;
      if(queued){ setTimeout(tryStartQueued,1500); } }
    else if(d.type==="monitor") pushMon(d);
    else if(d.type==="close"){ es.close(); es=null; }
  };
}
$("pushMode").onchange=connect;
connect();

/* ---- 报告中心 ---- */
async function loadReports(){
  const r=await fetch("/api/testrun/reports"); const d=await r.json();
  const tb=$("repRows");
  if(!d.reports.length){tb.innerHTML='<tr><td colspan="6" style="color:var(--mut)">暂无报告</td></tr>';return;}
  // v3.55：分页（报告 94+ 份）
  renderPager("repPager",d.reports.length,PG_DEF_SIZE,loadReports);
  const view=pageSlice(d.reports,"repPager",PG_DEF_SIZE);
  tb.innerHTML=view.map(p=>`<tr>
    <td class="mono">${p.file}</td><td>${p.suite||""}</td>
    <td><span class="tag ${p.pass===p.total?"p":"f"}">${p.pass}/${p.total}</span></td>
    <td>${p.wall!=null?p.wall+"s":""}</td><td>${(p.started||"").replace("_"," ")}</td>
    <td><a href="#" onclick="showRep('${p.file}');return false" style="color:var(--blue)">查看摘要</a>${p.html?` | <a href="/reports/html/${p.file.replace(".json",".html")}" target="_blank" style="color:var(--blue)">HTML 报告</a>`:` | <a href="#" onclick="mkRep('${p.file}');return false" style="color:var(--mut)">生成 HTML</a>`}</td></tr>`).join("");
}
async function mkRep(fn){
  const r=await fetch("/api/testrun/mkreport",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({file:fn})});
  const d=await r.json();
  if(d.ok){ loadReports(); } else { alert("生成失败: "+(d.error||"")); }
}
async function showRep(fn){
  const r=await fetch("/api/testrun/report?name="+encodeURIComponent(fn));
  const d=await r.json();
  const rows=(d.results||[]).map(t=>`<tr><td class="mono">${t.id}</td><td>${t.name}</td>
    <td><span class="tag ${t.passed?"p":"f"}">${t.passed?"PASS":"FAIL"}</span></td>
    <td>${t.wall}s</td><td>${(t.judges||[]).map(j=>`<div class="jline">${j.pass?"✓":(j.soft?"⚠":"✗")} ${j.kind}: ${j.detail}</div>`).join("")}</td></tr>`).join("");
  $("repDetail").innerHTML=`<h3 style="font-size:14px;margin-bottom:8px">${fn} — ${d.pass}/${d.total} 通过，墙钟 ${d.wall_sec}s</h3>
    <table><thead><tr><th style="width:110px">任务</th><th style="width:190px">名称</th><th style="width:70px">结果</th>
    <th style="width:70px">耗时</th><th>判分明细</th></tr></thead><tbody>${rows}</tbody></table>`;
}

/* ---- 初始化 ---- */
$("monLegend").innerHTML=Object.values(NODES).map(v=>`<span><i style="background:${v[1]}"></i>${v[0]}</span>`).join("");
loadSuites(); loadReports(); loadTrend();
</script>"""

# ---- 拓扑注入：把 cluster.json 派生的节点映射填进页面模板占位符 ----
_ROLE_COLOR = {"orch": "#1e5eff", "data": "#12b76a", "sandbox": "#f4a100", "obs": "#8b5cf6"}


def _topo_nodes_js():
    out = {}
    for n in NODES:
        short = n["name"].replace("agent-", "")
        out[n["ip"]] = ["%s %s" % (short, n["role_cn"]), _ROLE_COLOR.get(n["role"], "#68789b")]
    return json.dumps(out, ensure_ascii=False)


TEST_HTML = _page_shell("测试中心 · 测试向导", "testcenter",
                        TEST_BODY).replace("__TOPO_NODES_JS__", _topo_nodes_js())


# ---------------- 测试集管理独立页（v0.11 批次3：题目库+试跑 / 套件管理 / 导入导出） ----------------
TS_BODY = r"""
<style>
.tc-tabs{display:flex;gap:8px;margin:0 0 16px}
.tc-tab{padding:9px 20px;border:1px solid var(--line);border-radius:8px;background:#fff;color:var(--mut);font-size:13.5px;font-weight:600;cursor:pointer}
.tc-tab.on{background:var(--blue);border-color:var(--blue);color:#fff}
.tc-pane[hidden]{display:none}
button.ghost{background:#fff;color:var(--mut)}
#bankTbl td,#suiteTbl td{font-size:12.5px;padding:6px 8px}
#bankForm label{color:var(--ink)}
.jrow td{padding:4px 6px;vertical-align:middle}
#bankForm input,#bankForm select,#bankForm textarea{font-size:12.5px}
.sucard{border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin:10px 0;background:#fff}
.sucard b{font-size:14px}
.tyrow{display:flex;align-items:center;gap:10px;padding:4px 0;font-size:12.5px}
</style>
<div class="wrap">
  <div class="pagehead"><h2>测试集管理</h2>
    <span class="mut" style="font-size:12.5px">题目库 · 套件 · 类型 · 导入导出（判据可视化编排，全量即改即生效）</span>
    <a href="/testcenter" style="margin-left:auto;font-size:13px;color:var(--blue);text-decoration:none">去测试向导 →</a>
  </div>
  <div class="tc-tabs">
    <button class="tc-tab on" data-t="bank">① 题目库</button>
    <button class="tc-tab" data-t="aigen">② AI 出题</button>
    <button class="tc-tab" data-t="suite">③ 套件管理</button>
    <button class="tc-tab" data-t="io">④ 导入导出</button>
  </div>

  <div class="tc-pane" id="pane-bank">
    <div class="panel" id="bankListPanel">
      <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
        <h3 style="margin:0">任务集（<span id="mgrCount">0</span> 道）</h3>
        <span class="mut" style="font-size:12.5px">类型</span>
        <select id="fltType" style="font-size:12.5px"><option value="">全部</option></select>
        <span class="mut" style="font-size:12.5px">级别</span>
        <select id="fltLevel" style="font-size:12.5px"><option value="">全部</option><option>light</option><option>medium</option><option>heavy</option></select>
        <button id="mgrNew" style="margin-left:auto">＋ 新建任务</button>
      </div>
      <table id="bankTbl" style="margin-top:10px"><thead><tr><th style="width:120px">ID</th><th style="width:150px">名称</th>
        <th style="width:60px">级别</th><th style="width:72px">类型</th><th style="width:60px">超时</th>
        <th style="width:64px">判据</th><th style="width:300px">所属套件</th><th>操作</th></tr></thead>
        <tbody id="mgrRows"><tr><td colspan="8" style="color:var(--mut)">加载中…</td></tr></tbody></table>
      <div id="mgrPager"></div>
      <div class="hint">新增任务后需挂入套件才会被套件跑测执行；也可在测试向导「发起跑测」页直接填任务ID单跑。删除任务会同时从所属套件中自动移除。</div>
    </div>
    <div class="panel" id="bankForm" hidden>
      <h3 id="mgrFormTitle">新建任务</h3>
      <div style="display:flex;gap:14px;flex-wrap:wrap">
        <label>ID <input type="text" id="tfId" size="12" placeholder="如 LT-TOOL-02"></label>
        <label>名称 <input type="text" id="tfName" size="14" placeholder="任务简称"></label>
        <label>级别 <select id="tfLevel"><option value="light">light</option><option value="medium">medium</option><option value="heavy">heavy</option></select></label>
        <label>类型 <select id="tfType"></select></label>
        <label>超时(秒) <input type="number" id="tfTimeout" value="180" min="10" max="3600" style="width:80px"></label>
        <label>标签 <input type="text" id="tfTags" size="14" placeholder="逗号分隔，可空"></label>
      </div>
      <div style="margin-top:10px"><label>任务指令 query<br>
        <textarea id="tfQuery" rows="3" style="width:100%" placeholder="一句话交代清目标与工具面约束"></textarea></label></div>
      <div style="margin-top:10px"><label>setup 夹具代码（跑题前在沙箱 /workspace 执行 python，可空）<br>
        <textarea id="tfSetup" rows="3" style="width:100%;font-family:Consolas,monospace;font-size:12px" placeholder="如：生成数据文件、造初始状态"></textarea></label>
        <div class="hint">留空表示不注入夹具；语法错误会在保存时被拒绝。</div></div>
      <div style="margin-top:10px"><label>预期行为 behavior（人工审阅用，每行一条，可空）<br>
        <textarea id="tfBehavior" rows="2" style="width:100%" placeholder="如：调用 run_python 在沙箱执行"></textarea></label></div>
      <div style="margin-top:10px">
        <b style="font-size:13px">判分判据 judge（全部通过才算任务通过）</b>
        <table style="margin-top:6px"><thead><tr><th style="width:190px">判据类型</th><th>参数</th><th style="width:44px"></th></tr></thead>
          <tbody id="tfJudgeRows"></tbody></table>
        <button id="tfAddJudge" style="margin-top:8px">＋ 加一条判据</button>
        <div class="hint" style="margin-top:6px">参数填写规则随类型变化：contains=子串；contains_all=逗号分隔多子串；regex=正则；tool_used=工具名(逗号分隔,支持 run_* 通配)；skill_hit=skill名(留空=命中任意)；file_exists=/workspace相对路径；file_contains=路径+逗号分隔包含串；sandbox_python=代码+期望输出；latency_max=秒数。</div>
      </div>
      <div style="margin-top:14px;display:flex;gap:10px">
        <button id="tfSave">保存</button>
        <button id="tfCancel" class="ghost">取消</button>
        <span id="tfMsg" style="color:var(--bad);font-size:12.5px;align-self:center"></span>
      </div>
    </div>
    <div class="panel" id="dryPanel" hidden>
      <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
        <h3 style="margin:0" id="dryTitle">单题试跑</h3>
        <span id="dryBadge" style="font-size:13px"></span>
        <span class="mut" style="font-size:12.5px" id="dryElapsed"></span>
        <span style="margin-left:auto;display:flex;gap:12px;align-items:center">
          <a href="/console" target="_blank" style="color:var(--blue);font-size:13px;text-decoration:none">去对话台继续 →</a>
          <button id="dryClose" class="ghost">关闭</button>
        </span>
      </div>
      <div class="hint" style="margin-top:6px">与套件跑测同口径：同编排器 /task、同判分器、同 setup 夹具；user_id 隔离为 dryrun-&lt;id&gt;-&lt;时间戳&gt;，不污染跑测历史会话。试跑针对<strong>已保存</strong>的任务版本；套件跑测进行中时试跑将被拒绝。</div>
      <table style="margin-top:10px"><thead><tr><th style="width:70px">结果</th><th style="width:180px">判据类型</th><th>判分明细</th></tr></thead>
        <tbody id="dryJudgeRows"><tr><td colspan="3" class="mut">尚未发起</td></tr></tbody></table>
      <div id="dryMeta" style="margin-top:8px;font-size:12.5px;color:var(--mut)"></div>
      <div style="margin-top:8px"><b style="font-size:13px">答案摘要（末条 AI 消息，前 600 字）</b>
        <pre id="dryAns" style="white-space:pre-wrap;word-break:break-word;background:#f6f8fb;border:1px solid var(--line);border-radius:8px;padding:10px;font-size:12.5px;max-height:260px;overflow:auto"></pre></div>
      <div id="critBox" style="margin-top:16px;padding-top:12px;border-top:1px dashed var(--line)">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <b style="font-size:13px">判据草稿</b><span class="mut" style="font-size:12px">机器起草 · 逐条勾选/修改 · 确认后才写入题目</span>
          <span id="critHint" style="font-size:12px;color:var(--mut)"></span>
          <span style="margin-left:auto;display:flex;gap:8px">
            <button id="critReload" class="ghost">重新起草</button>
            <button id="critApply">确认勾选项并入判据</button>
          </span>
        </div>
        <table style="margin-top:8px"><thead><tr><th style="width:42px">勾选</th><th style="width:150px">判据类型</th><th>参数（可编辑）</th><th style="width:64px">置信度</th><th style="width:230px">来源与依据</th></tr></thead>
          <tbody id="critRows"><tr><td colspan="5" class="mut">试跑完成后自动起草</td></tr></tbody></table>
      </div>
      <div id="stabBox" style="margin-top:16px;padding-top:12px;border-top:1px dashed var(--line)">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <b style="font-size:13px">稳定性检测</b><span class="mut" style="font-size:12px">同题连跑，逐条比对判据是否每次都过</span>
          <span id="stabHint" style="font-size:12px;color:var(--mut)"></span>
          <span style="margin-left:auto;display:flex;gap:8px">
            <button id="stabRun" class="ghost">连跑 3 次</button>
            <button id="stabCancel" class="ghost" hidden>取消</button>
          </span>
        </div>
        <div id="stabBody" style="margin-top:8px"></div>
      </div>
    </div>
    <div class="panel">
      <h3>任务类型管理（受控扩展）</h3>
      <div id="typeList"><span class="mut">加载中…</span></div>
      <div style="display:flex;gap:10px;margin-top:8px;align-items:center">
        <input type="text" id="newType" size="16" placeholder="新类型名（小写字母开头）">
        <button id="typeAdd">＋ 新增类型</button>
        <span class="mut" style="font-size:12px">可新增；有任务引用的类型不可删除；light/medium/heavy 为档位语义，与类型无关。</span>
      </div>
    </div>
  </div>

  <div class="tc-pane" id="pane-aigen" hidden>
    <div class="panel">
      <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
        <h3 style="margin:0">AI 出题（草稿区）</h3>
        <span id="aiBadge" class="mut">空闲</span>
        <span class="mut" style="font-size:12.5px;margin-left:auto">模型 <code id="aiModel">agent-main</code></span>
      </div>
      <div style="display:flex;gap:14px;flex-wrap:wrap;margin-top:10px;align-items:flex-end">
        <label>数量 <input type="number" id="ai_n" value="1" min="1" max="5" style="width:70px"></label>
        <label>领域 / 场景 <input type="text" id="ai_domain" size="26" placeholder="如：日志分析、销售数据核对、配置修复"></label>
        <label>级别 <select id="ai_level"><option>light</option><option selected>medium</option><option>heavy</option></select></label>
        <label>类型 <select id="ai_type"></select></label>
        <button id="aiGen">开始出题</button>
        <span id="aiMsg" class="mut" style="font-size:12.5px"></span>
      </div>
      <div class="hint">出的是本系统自己的题目格式（query + 判据 DSL + setup 夹具代码），与手工题同库同构；生成即入草稿并标「AI 草稿」，点「采纳」才转正，判据不自动进基线。</div>
      <table style="margin-top:10px"><thead><tr><th style="width:180px">ID</th><th>名称</th>
        <th style="width:110px">级别 / 类型</th><th style="width:56px">判据</th>
        <th style="width:150px">最近试跑</th><th style="width:130px">录制</th>
        <th style="width:230px">操作</th></tr></thead>
        <tbody id="aiRows"><tr><td colspan="7" class="mut">加载中…</td></tr></tbody></table>
      <div class="hint">草稿共 <b id="aiCount">0</b> 道；试跑与题目库同口径（同编排器 / 同判分器 / 同 setup 夹具），点「试跑」会跳到题目库页展示逐条判据结果。</div>
      <details style="margin-top:8px"><summary class="mut" style="font-size:12.5px;cursor:pointer">生成日志</summary>
        <div id="aiLog" role="log" style="white-space:pre-wrap;font-family:Consolas,monospace;background:#f6f8fb;border:1px solid var(--line);border-radius:8px;padding:10px;font-size:12px;max-height:240px;overflow:auto">（暂无）</div></details>
    </div>

    <div class="panel" id="recPanel" hidden>
      <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
        <h3 style="margin:0">一键录制 <span id="recId" class="mono" style="font-size:14px"></span></h3>
        <span id="recBadge" class="mut">—</span>
        <button id="recCancelBtn" class="ghost" style="margin-left:auto" hidden>取消录制</button>
      </div>
      <div id="recSteps" style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px"></div>
      <div class="hint" style="margin-top:8px">录制会把网关临时切到录制 / 回放通道（约 1~2 分钟），期间平台不能跑其他任务，结束后自动恢复真实通道。fixtures 落 <code>mock/fixtures_ai</code>，label 为 <code>ai-&lt;题号&gt;</code>，与 TB2 权威集物理隔离；快照不一致会直接判 INVALID 而不是静默 miss。</div>
      <div id="recResult" style="margin-top:8px;font-size:13px"></div>
      <div id="recLog" role="log" style="white-space:pre-wrap;font-family:Consolas,monospace;background:#f6f8fb;border:1px solid var(--line);border-radius:8px;padding:10px;font-size:12px;max-height:260px;overflow:auto;margin-top:8px">（暂无）</div>
    </div>
  </div>

  <div class="tc-pane" id="pane-suite" hidden>
    <div class="panel">
      <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
        <h3 style="margin:0">套件（<span id="suiteCount">0</span> 个）</h3>
        <span class="mut" style="font-size:12.5px">勾选成员后保存；套件即「发起跑测」的卡片目标，改动即时生效</span>
      </div>
      <div id="suiteMgrList" style="margin-top:6px"><span class="mut">加载中…</span></div>
      <div class="hint">删除套件不影响任务本身与历史报告；测试向导的套件卡片将实时反映增删。</div>
    </div>
    <div class="panel">
      <h3>新建套件</h3>
      <div style="display:flex;gap:12px;flex-wrap:wrap;align-items:center">
        <label>名称 <input type="text" id="nsName" size="14" placeholder="小写字母开头，如 regression"></label>
        <label>描述 <input type="text" id="nsDesc" size="24" placeholder="一句话说明用途，可空"></label>
        <button id="nsCreate">创建套件</button>
        <span id="nsMsg" style="color:var(--bad);font-size:12.5px"></span>
      </div>
    </div>
  </div>

  <div class="tc-pane" id="pane-io" hidden>
    <div class="panel">
      <h3>导出</h3>
      <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
        <span class="mut" style="font-size:12.5px">范围</span>
        <select id="expScope" style="font-size:12.5px">
          <option value="all">全部任务</option>
          <option value="sel">勾选任务</option>
        </select>
        <button id="expJson">导出 JSON（保真，含套件）</button>
        <button id="expCsv" class="ghost">导出 CSV（Excel 可开）</button>
        <button id="expTpl" class="ghost">下载导入模板 CSV</button>
      </div>
      <div id="expSel" hidden style="margin-top:10px;display:flex;gap:12px;flex-wrap:wrap"></div>
      <div class="hint" style="margin-top:8px">JSON 为全量保真格式（任务全部字段＋套件＋类型清单），可作备份与跨环境迁移；CSV 面向人工批改（含 BOM，Excel 直接打开），判据列为一行一条 DSL（<code>类型:参数</code>），沙箱判分代码等复杂判据以单行 JSON 表示。推荐流程：导出 CSV → Excel 批量修改 → 导入回写。</div>
    </div>
    <div class="panel">
      <h3>导入（预览确认制）</h3>
      <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
        <input type="file" id="impFile" accept=".json,.csv">
        <button id="impParse">解析并预览</button>
        <span id="impMsg" style="color:var(--bad);font-size:12.5px"></span>
      </div>
      <div id="impSum" style="margin-top:10px;font-size:13px"></div>
      <div id="impPrevWrap" hidden>
        <table id="impTbl" style="margin-top:8px"><thead><tr>
          <th style="width:70px">状态</th><th style="width:120px">ID</th><th style="width:140px">名称</th>
          <th style="width:110px">级别/类型</th><th>query（截断）</th><th style="width:56px">判据</th>
          <th style="width:240px">校验说明</th></tr></thead>
          <tbody id="impRows"><tr><td colspan="7" class="mut">—</td></tr></tbody></table>
        <div id="impSuites" style="margin-top:8px;font-size:12.5px"></div>
        <div style="margin-top:12px;display:flex;gap:10px;align-items:center">
          <button id="impCommit">确认导入</button>
          <span class="mut" style="font-size:12.5px">仅入库校验通过条目；「覆盖」为同 ID 更新；套件成员为并集合并，不摘除既有成员。</span>
        </div>
      </div>
    </div>
  </div>
</div>
<script>
"use strict";
const $=id=>document.getElementById(id);
const escHtml=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const KINDS=["answer_contains","answer_contains_all","answer_regex","tool_used","tool_not_used",
             "skill_hit","sandbox_file_exists","sandbox_file_contains","sandbox_python","latency_max"];
const KIND_LABEL={answer_contains:"答案含子串",answer_contains_all:"答案含全部子串",answer_regex:"答案匹配正则",
  tool_used:"调用了工具",tool_not_used:"全程未调工具",skill_hit:"命中 skill",
  sandbox_file_exists:"沙箱文件存在",sandbox_file_contains:"沙箱文件含内容",sandbox_python:"沙箱跑判分代码",latency_max:"耗时上限(秒)"};
const VAL_PH={answer_contains:"子串",answer_contains_all:"多个子串,逗号分隔",answer_regex:"正则表达式",
  tool_used:"工具名,逗号分隔,支持 run_*",skill_hit:"skill 名,留空=命中任意",sandbox_file_exists:"/workspace 相对路径",latency_max:"秒数"};
let MGR={tasks:[],suites:[],refs:{},types:[]}, editingId=null, fltType="", fltLevel="";

/* ---- Tab 切换 ---- */
function switchTab(t){
  document.querySelectorAll(".tc-tab").forEach(b=>b.classList.toggle("on",b.dataset.t===t));
  ["bank","aigen","suite","io"].forEach(k=>{$("pane-"+k).hidden=(k!==t);});
  if(t==="aigen") loadAI();
}
document.querySelectorAll(".tc-tab").forEach(b=>b.onclick=()=>switchTab(b.dataset.t));

/* ---- 数据装载 ---- */
async function loadMgr(){
  const d=await (await fetch("/api/testtasks")).json();
  MGR.tasks=d.tasks||[]; MGR.suites=d.suites||[]; MGR.types=d.types||[];
  renderTypeUI(); renderMgrRows(); renderSuiteMgr(); renderExpSel();
}
function renderTypeUI(){
  const sel=$("tfType");
  if(sel.options.length!==MGR.types.length){
    sel.innerHTML=MGR.types.map(t=>`<option value="${escHtml(t)}">${escHtml(t)}</option>`).join("");
    $("fltType").innerHTML='<option value="">全部</option>'+MGR.types.map(t=>`<option value="${escHtml(t)}" ${t===fltType?"selected":""}>${escHtml(t)}</option>`).join("");
  }
  const cnt={}; MGR.tasks.forEach(t=>{cnt[t.type||""]=(cnt[t.type||""]||0)+1;});
  $("typeList").innerHTML=MGR.types.map(t=>`<div class="tyrow"><code>${escHtml(t)}</code>
    <span class="mut">${cnt[t]||0} 道任务引用</span>
    <a href="javascript:void(0)" data-tdel="${escHtml(t)}" style="color:var(--bad);margin-left:auto">删除</a></div>`).join("");
}
$("typeList").addEventListener("click",async e=>{
  const a=e.target.closest("a[data-tdel]"); if(!a) return;
  if(!confirm("删除类型 "+a.dataset.tdel+"？（有任务引用时会被拒绝）")) return;
  const r=await fetch("/api/testtypes",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({action:"delete",name:a.dataset.tdel})});
  const d=await r.json();
  if(d.ok) loadMgr(); else alert("删除失败: "+(d.error||r.status));
});
$("typeAdd").onclick=async()=>{
  const name=$("newType").value.trim(); if(!name) return;
  const r=await fetch("/api/testtypes",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({action:"create",name})});
  const d=await r.json();
  if(d.ok){ $("newType").value=""; loadMgr(); } else alert("新增失败: "+(d.error||r.status));
};

/* ========== 通用分页组件 ========== */
const PG={};                       // PG[容器id] = {page, size}
const PG_DEF_SIZE=20;
function pgState(id,size){
  if(!PG[id]) PG[id]={page:1,size:size||PG_DEF_SIZE};
  return PG[id];
}
/** 渲染页码条；pages 总页数，cur 当前页 */
function renderPager(id,total,size,onGo){
  const st=pgState(id,size);
  const pages=Math.max(1,Math.ceil(total/st.size));
  if(st.page>pages) st.page=pages;
  if(st.page<1) st.page=1;
  const from=total?(st.page-1)*st.size+1:0;
  const to=Math.min(total,st.page*st.size);
  let btns="";
  const mk=(p,label,dis,cur)=>
    `<button data-pg="${p}" data-pgfor="${id}" ${dis?"disabled":""} class="${cur?"pg-cur":""}">${label}</button>`;
  btns+=mk(st.page-1,"‹ 上一页",st.page<=1,false);
  // 页码窗口：首页、末页恒显，当前页前后各 2 页
  const win=[];
  for(let p=1;p<=pages;p++){
    if(p===1||p===pages||Math.abs(p-st.page)<=2) win.push(p);
  }
  let last=0;
  for(const p of win){
    if(last&&p-last>1) btns+='<span class="pg-gap">…</span>';
    btns+=mk(p,String(p),false,p===st.page);
    last=p;
  }
  btns+=mk(st.page+1,"下一页 ›",st.page>=pages,false);
  const el=document.getElementById(id);
  if(!el) return;
  el.className="pager";
  el.innerHTML=
    `<span class="pg-info">共 ${total} 条</span>`+
    `<span>第 ${from}-${to} 条</span>`+
    `<span style="margin-left:auto">每页`+
    `<select class="pg-size" data-pgsize="${id}">`+
      [10,20,50,100].map(n=>`<option value="${n}" ${n===st.size?"selected":""}>${n}</option>`).join("")+
    `</select> 条</span>`+btns;
  el.querySelectorAll("button[data-pg]").forEach(b=>{
    b.onclick=()=>{ PG[id].page=Number(b.dataset.pg); onGo(); };
  });
  const sel=el.querySelector("select[data-pgsize]");
  if(sel) sel.onchange=()=>{ PG[id].size=Number(sel.value); PG[id].page=1; onGo(); };
}
/** 切片当前页数据 */
function pageSlice(arr,id,size){
  const st=pgState(id,size);
  const pages=Math.max(1,Math.ceil(arr.length/st.size));
  if(st.page>pages) st.page=pages;
  if(st.page<1) st.page=1;
  return arr.slice((st.page-1)*st.size, st.page*st.size);
}
/** 重置到第 1 页（筛选条件变化时用） */
function pgReset(id){ if(PG[id]) PG[id].page=1; }
/* ========== end 分页组件 ========== */

/* ---- 题目库：列表 / 表单 / CRUD ---- */
function renderMgrRows(){
  const rows=MGR.tasks.filter(t=>(!fltType||t.type===fltType)&&(!fltLevel||t.level===fltLevel));
  $("mgrCount").textContent=MGR.tasks.length;
  // v3.55：分页（题库 127+ 条，全量渲染卡顿）
  renderPager("mgrPager",rows.length,PG_DEF_SIZE,renderMgrRows);
  const view=pageSlice(rows,"mgrPager",PG_DEF_SIZE);
  $("mgrRows").innerHTML=view.map(t=>`<tr>
    <td class="mono" style="white-space:nowrap">${escHtml(t.id)}${t.ai_draft?' <span style="background:#fff7e6;color:#b45309;font-size:11px;padding:1px 6px;border-radius:8px">AI草稿</span>':((t.task&&t.task.origin==='ai')?' <span style="background:#eafaef;color:#067647;font-size:11px;padding:1px 6px;border-radius:8px">自制</span>':'')}</td><td>${escHtml(t.name||"")}</td>
    <td><span class="mut">${escHtml(t.level||"")}</span></td><td>${escHtml(t.type||"")}</td>
    <td class="mut">${t.timeout??"-"}</td><td class="mut">${t.n_judge??0} 条</td>
    <td class="mut" title="${escHtml((t.suites||[]).join("、"))}">${(t.suites||[]).map(escHtml).join("、")||"—"}</td>
    <td><a href="javascript:void(0)" data-act="edit" data-id="${escHtml(t.id)}">编辑</a> ·
        <a href="javascript:void(0)" data-act="dry" data-id="${escHtml(t.id)}">试跑</a> ·
        <a href="javascript:void(0)" data-act="del" data-id="${escHtml(t.id)}" style="color:var(--bad)">删除</a></td>
  </tr>`).join("")||'<tr><td colspan="8" style="color:var(--mut)">无符合条件的任务。</td></tr>';
}
$("fltType").onchange=e=>{fltType=e.target.value; pgReset("mgrPager"); renderMgrRows();};
$("fltLevel").onchange=e=>{fltLevel=e.target.value; pgReset("mgrPager"); renderMgrRows();};
$("mgrRows").addEventListener("click",e=>{
  const a=e.target.closest("a[data-act]"); if(!a) return;
  if(a.dataset.act==="edit") openForm(a.dataset.id);
  else if(a.dataset.act==="dry") openDry(a.dataset.id);
  else delTask(a.dataset.id);
});
$("mgrNew").onclick=()=>openForm(null);

function jrow(kind,j){
  j=j||{}; const ph=VAL_PH[kind]||"";
  const valArr=Array.isArray(j.value)?j.value.join(","):(j.value===true?"":(j.value??""));
  let param="";
  if(kind==="sandbox_python"){
    param=`<textarea class="j-code" rows="2" style="width:96%" placeholder="判分 python 代码">${escHtml(j.code||"")}</textarea>
      <span class="mut" style="margin-left:6px">期望输出</span><input class="j-expect" value="${escHtml(j.expect||"OK")}" style="width:64px;margin:0 4px">
      <span class="mut">超时</span><input class="j-ctimeout" type="number" value="${j.timeout||60}" style="width:58px">`;
  }else if(kind==="tool_not_used"){
    param='<span class="mut">无需参数（校验全程未调用任何工具）</span>';
  }else if(kind==="sandbox_file_contains"){
    param=`<input class="j-val" value="${escHtml(j.value||"")}" placeholder="/workspace 相对路径" style="width:150px">
      <span class="mut" style="margin-left:6px">含任一</span><input class="j-any" value="${escHtml((j.any||[]).join(","))}" placeholder="逗号分隔" style="width:160px">`;
  }else{
    param=`<input class="j-val" value="${escHtml(valArr)}" placeholder="${ph}" style="width:85%">`;
  }
  return `<tr class="jrow" data-kind="${kind}"><td>
      <select class="j-kind" style="width:100%">${KINDS.map(k=>`<option value="${k}" ${k===kind?"selected":""}>${KIND_LABEL[k]||k}</option>`).join("")}</select></td>
    <td>${param}</td>
    <td><a href="javascript:void(0)" class="jdel" style="color:var(--bad)">删</a></td></tr>`;
}
$("tfJudgeRows").addEventListener("click",e=>{ if(e.target.classList.contains("jdel")) e.target.closest("tr").remove(); });
$("tfJudgeRows").addEventListener("change",e=>{
  if(!e.target.classList.contains("j-kind")) return;
  const tr=e.target.closest("tr");
  tr.outerHTML=jrow(e.target.value);
});
$("tfAddJudge").onclick=()=>{ $("tfJudgeRows").insertAdjacentHTML("beforeend",jrow("answer_contains")); };

function openForm(id){
  editingId=id;
  const t=id?(MGR.tasks.find(x=>x.id===id)||{}).task||{}:{};
  $("mgrFormTitle").textContent=id?("编辑任务 "+id):"新建任务";
  $("tfId").value=id||""; $("tfId").readOnly=!!id;
  $("tfName").value=t.name||""; $("tfLevel").value=t.level||"light"; $("tfType").value=t.type||MGR.types[0]||"tool";
  $("tfTimeout").value=t.timeout||180; $("tfTags").value=(t.tags||[]).join(",");
  $("tfQuery").value=t.query||"";
  $("tfSetup").value=(t.setup&&t.setup.code)||"";
  const beh=(t.expected&&t.expected.behavior)||t.behavior||[];
  $("tfBehavior").value=beh.join("\n");
  const js=(t.expected&&t.expected.judge)||t.judge||[];
  $("tfJudgeRows").innerHTML=js.map(j=>jrow(j.kind,j)).join("")||jrow("answer_contains");
  $("tfMsg").textContent="";
  $("bankForm").hidden=false;
  $("bankForm").scrollIntoView({behavior:"smooth",block:"start"});
}
$("tfCancel").onclick=()=>{ $("bankForm").hidden=true; editingId=null; };

function collectTask(){
  const judges=[];
  document.querySelectorAll("#tfJudgeRows tr.jrow").forEach(tr=>{
    const j={kind:tr.dataset.kind}, g=c=>tr.querySelector("."+c);
    if(tr.dataset.kind==="sandbox_python"){
      j.code=g("j-code").value; j.expect=g("j-expect").value.trim()||"OK"; j.timeout=+g("j-ctimeout").value||60;
    }else if(tr.dataset.kind==="tool_not_used"){
    }else if(tr.dataset.kind==="sandbox_file_contains"){
      j.value=g("j-val").value.trim(); j.any=g("j-any").value.split(",").map(x=>x.trim()).filter(Boolean);
    }else{
      const raw=g("j-val").value.trim(), k=tr.dataset.kind;
      if(k==="skill_hit"&&!raw) j.value=true;
      else if(k==="answer_contains_all") j.value=raw.split(",").map(x=>x.trim()).filter(Boolean);
      else if(k==="tool_used"){ const a=raw.split(",").map(x=>x.trim()).filter(Boolean); j.value=a.length===1?a[0]:a; }
      else if(k==="latency_max") j.value=+raw||0;
      else j.value=raw;
    }
    judges.push(j);
  });
  return {id:$("tfId").value.trim(), name:$("tfName").value.trim(),
          level:$("tfLevel").value, type:$("tfType").value, timeout:+$("tfTimeout").value||180,
          tags:$("tfTags").value.split(",").map(x=>x.trim()).filter(Boolean),
          query:$("tfQuery").value.trim(),
          behavior:$("tfBehavior").value.split("\n").map(x=>x.trim()).filter(Boolean),
          setup:($("tfSetup").value.trim()?{code:$("tfSetup").value,timeout:60}:null),
          judge:judges};
}
$("tfSave").onclick=async()=>{
  $("tfMsg").textContent="";
  const body={action:editingId?"update":"create", task:collectTask()};
  if(editingId) body.orig_id=editingId;
  try{
    const r=await fetch("/api/testtasks",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
    const d=await r.json();
    if(d.ok){ $("bankForm").hidden=true; editingId=null; loadMgr(); }
    else $("tfMsg").textContent=d.error||("保存失败 HTTP "+r.status);
  }catch(e){ $("tfMsg").textContent="请求异常: "+e; }
};
async function delTask(id){
  const t=MGR.tasks.find(x=>x.id===id);
  const refs=(t&&t.suites)||[];
  if(!confirm("删除任务 "+id+"？"+(refs.length?("\n该任务属于套件: "+refs.join("、")+"，删除后将从套件中移除。"):""))) return;
  const r=await fetch("/api/testtasks",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({action:"delete",id})});
  const d=await r.json();
  if(d.ok) loadMgr(); else alert("删除失败: "+(d.error||r.status));
}

/* ---- AI 出题（v4.3-C1） ---- */
let AI={drafts:[],state:{},types:[],kinds:[],model:""}, AI_TIMER=null;
async function loadAI(){
  try{
    const d=await (await fetch("/api/aigen")).json();
    if(!d.ok) return;
    AI=d; renderAI();
  }catch(e){}
}
function renderAI(){
  const st=AI.state||{};
  $("aiBadge").innerHTML = st.status==="running"
    ? '<span style="color:#1e5eff;font-weight:600">生成中 '+(st.done||0)+'/'+(st.total||0)+'</span>'
    : (st.status==="failed" ? '<span style="color:var(--bad);font-weight:600">上次生成失败</span>'
                            : '<span class="mut">空闲</span>');
  $("aiModel").textContent=AI.model||"agent-main";
  const sel=$("ai_type");
  if(sel.options.length!==(AI.types||[]).length){
    sel.innerHTML=(AI.types||[]).map(t=>'<option value="'+escHtml(t)+'">'+escHtml(t)+'</option>').join("");
  }
  const ds=AI.drafts||[];
  $("aiCount").textContent=ds.length;
  $("aiRows").innerHTML=ds.map(d=>{
    const t=d.trial||{};
    const trial=t.ts?('<span style="color:'+(t.passed?'#12b76a':'var(--bad)')+';font-weight:600">'+(t.passed?'✓ 通过':'✗ 未通过')+'</span> <span class="mut">'+escHtml(String(t.wall??""))+'s · '+escHtml(t.ts)+'</span>'):'<span class="mut">—</span>';
    const rc=d.recording||null;
    const rcCell=!rc?'<span class="mut">未录制</span>'
      :('<span style="font-weight:600;color:'+(rc.verdict==='OK'?'#12b76a':'var(--bad)')+'">'+escHtml(rc.verdict||'')+'</span>'+
        '<div class="mut" style="font-size:11.5px">miss '+escHtml(String(rc.miss??'-'))+' / hits '+escHtml(String(rc.hits??'-'))+'</div>'+
        '<div class="mut" style="font-size:11px">'+escHtml(String(rc.at||'').slice(5))+'</div>');
    return '<tr><td class="mono">'+escHtml(d.id)+' <span style="background:#fff7e6;color:#b45309;font-size:11px;padding:1px 6px;border-radius:8px">AI草稿</span></td>'+
      '<td>'+escHtml(d.name||"")+'</td><td class="mut">'+escHtml(d.level||"")+' / '+escHtml(d.type||"")+'</td>'+
      '<td class="mut">'+(d.n_judge||0)+' 条</td><td>'+trial+'</td><td>'+rcCell+'</td>'+
      '<td><a href="javascript:void(0)" data-a="edit" data-id="'+escHtml(d.id)+'">编辑</a> · '+
      '<a href="javascript:void(0)" data-a="dry" data-id="'+escHtml(d.id)+'">试跑</a> · '+
      '<a href="javascript:void(0)" data-a="rec" data-id="'+escHtml(d.id)+'">录制</a> · '+
      '<a href="javascript:void(0)" data-a="adopt" data-id="'+escHtml(d.id)+'">入库</a> · '+
      '<a href="javascript:void(0)" data-a="del" data-id="'+escHtml(d.id)+'" style="color:var(--bad)">删除</a></td></tr>';
  }).join("")||'<tr><td colspan="7" class="mut">还没有 AI 草稿。填好领域与数量后点「开始出题」。</td></tr>';
  $("aiLog").textContent=(st.log||[]).join(String.fromCharCode(10))||"（暂无）";
}
$("aiRows").addEventListener("click",async e=>{
  const a=e.target.closest("a[data-a]"); if(!a) return;
  const id=a.dataset.id, act=a.dataset.a;
  if(act==="edit"){ switchTab("bank"); await loadMgr(); openForm(id); return; }
  if(act==="dry"){ switchTab("bank"); await loadMgr(); openDry(id); return; }
  if(act==="rec"){ startRecord(id); return; }
  if(act==="adopt"){
    if(!confirm("入库 "+id+"？\n\n入库 = 摘掉 AI 草稿标记 + 收入「自制题集」套件，之后可被门禁引用。建议先「录制」验证回放零 miss。")) return;
    const d=await (await fetch("/api/publish",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id})})).json();
    if(!d.ok){ alert("入库失败: "+(d.error||"?")); return; }
    await loadAI(); loadMgr();
    alert("已入库："+id+"（套件 selfmade，现有 "+((d.suite_tasks||[]).length)+" 道）");
    return;
  }
  if(act==="del"){
    if(!confirm("删除 AI 草稿 "+id+"？")) return;
    const d=await (await fetch("/api/aigen",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({action:"delete",id})})).json();
    if(!d.ok) alert("删除失败: "+(d.error||"?"));
    renderAI(); loadMgr(); return;
  }
});
$("aiGen").onclick=async()=>{
  const p={action:"generate",n:+$("ai_n").value||1,
           domain:$("ai_domain").value.trim(),
           level:$("ai_level").value,type:$("ai_type").value};
  if(!confirm("向当前接入模型出 "+p.n+" 道题？每道约 30~90 秒，生成后落为草稿。")) return;
  $("aiMsg").textContent="已开始，模型生成中…";
  const d=await (await fetch("/api/aigen",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify(p)})).json();
  if(!d.ok){ $("aiMsg").textContent="启动失败: "+(d.error||"?"); return; }
  if(AI_TIMER) clearInterval(AI_TIMER);
  AI_TIMER=setInterval(async()=>{
    await loadAI();
    if((AI.state||{}).status!=="running"){ clearInterval(AI_TIMER); AI_TIMER=null; $("aiMsg").textContent=""; loadMgr(); }
  },2500);
  loadAI();
};

/* ---- 一键录制（4.2c-3：快照 → 录制 → 回放校验 → 落档） ---- */
let REC_T=null;
function recRender(st){
  st=st||{};
  const steps=st.steps||[], cur=st.step||0;
  $("recSteps").innerHTML=steps.map((name,i)=>{
    const finished=(st.status!=="running"&&st.status!=="idle");
    const idx=i+1, done=(cur>idx)||(finished&&cur===idx), on=(cur===idx)&&!done;
    const bg=done?"#12b76a":(on?"#1e5eff":"#e6eaf2"), fg=(done||on)?"#fff":"#8a94a6";
    return '<span style="display:inline-flex;align-items:center;gap:6px;font-size:12.5px;font-weight:600;color:'+(done?"#12b76a":(on?"#1e5eff":"#8a94a6"))+'">'+
      '<span style="width:19px;height:19px;border-radius:50%;display:inline-flex;align-items:center;justify-content:center;font-size:11px;background:'+bg+';color:'+fg+'">'+(done?"✓":idx)+'</span>'+escHtml(name)+'</span>';
  }).join('<span style="color:#cfd6e4">→</span>');
  const map={running:"进行中",done:"完成",invalid:"快照不一致（INVALID）",failed:"未通过",cancelled:"已取消",idle:"空闲"};
  const col=(st.status==="done")?"#12b76a":((st.status==="failed"||st.status==="invalid")?"var(--bad)":"#1e5eff");
  $("recBadge").innerHTML='<b style="color:'+col+'">'+escHtml(map[st.status]||st.status||"—")+'</b>'+
    (st.attempt?' <span class="mut" style="font-size:12px">第 '+st.attempt+' 次尝试</span>':'');
  $("recLog").textContent=(st.log||[]).map(x=>String(x.ts||"")+" "+String(x.msg||"")).join(String.fromCharCode(10))||"（暂无）";
  $("recCancelBtn").hidden=(st.status!=="running");
  const r=st.result;
  if(r){
    const okk=r.verdict==="OK";
    $("recResult").innerHTML='<div style="padding:9px 11px;border-radius:8px;background:'+(okk?"#eafaef":"#fff1f0")+'">'+
      '<b style="color:'+(okk?"#12b76a":"var(--bad)")+'">'+escHtml(r.verdict||"")+'</b> · '+escHtml(r.reason||"")+
      '<div class="mut" style="font-size:12px;margin-top:2px">回放 miss '+escHtml(String(r.miss??"-"))+' / hits '+escHtml(String(r.hits??"-"))+
      ' · 尝试 '+escHtml(String(r.attempts??"-"))+' 次'+(r.manifest_path?(' · '+escHtml(String(r.manifest_path))):'')+'</div></div>';
  } else if(st.last){
    const L=st.last, okk=L.verdict==="OK";
    $("recResult").innerHTML='<div style="padding:9px 11px;border-radius:8px;background:#f6f8fb">'+
      '<span class="mut">最近一次录制：</span><b class="mono">'+escHtml(L.id||"")+'</b> '+
      '<b style="color:'+(okk?"#12b76a":"var(--bad)")+'">'+escHtml(L.verdict||"")+'</b>'+
      ' <span class="mut">miss '+escHtml(String(L.miss??"-"))+' / hits '+escHtml(String(L.hits??"-"))+
      ' · '+escHtml(String(L.at||""))+'</span></div>';
  } else $("recResult").innerHTML="";
}
async function recPoll(){
  let st;
  try{ st=await (await fetch("/api/record/state",{cache:"no-store"})).json(); }catch(e){ return; }
  recRender(st);
  if(st.status==="running"){ REC_T=setTimeout(recPoll,1500); }
  else { REC_T=null; loadAI(); loadMgr(); }
}
async function startRecord(id){
  if(!confirm("对 "+id+" 执行一键录制？\n\n流程：冻结环境快照 → 切录制通道跑一遍 → 切回放通道再跑一遍 → 校验零 miss → 恢复真实通道。\n约 1~2 分钟，期间平台不能跑其他任务。")) return;
  $("recPanel").hidden=false; $("recId").textContent=id; recRender({status:"running",step:0});
  try{ $("recPanel").scrollIntoView({behavior:"smooth",block:"nearest"}); }catch(e){}
  const d=await (await fetch("/api/record",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({id})})).json();
  if(!d.ok){ alert("启动失败: "+(d.error||"?")); recRender(d.state||{}); return; }
  if(REC_T) clearTimeout(REC_T);
  REC_T=setTimeout(recPoll,800);
}
$("recCancelBtn").onclick=async()=>{
  await fetch("/api/record/cancel",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"});
  $("recCancelBtn").disabled=true;
};

/* ---- 套件管理：成员编辑 + 新建/改名/描述/删除 ---- */
function renderSuiteMgr(){
  const all=MGR.tasks.map(t=>t.id);
  $("suiteCount").textContent=MGR.suites.length;
  $("suiteMgrList").innerHTML=MGR.suites.map(s=>`
    <div class="sucard">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
        <b>${escHtml(s.name)}</b>
        <input type="text" data-sdesc="${escHtml(s.name)}" value="${escHtml(s.desc||"")}" size="26"
               placeholder="套件描述" style="font-size:12.5px">
        <span class="mut" style="font-size:12.5px">${s.tasks.length} 道成员</span>
        <span style="margin-left:auto;display:flex;gap:10px">
          <a href="javascript:void(0)" data-sren="${escHtml(s.name)}">改名</a>
          <a href="javascript:void(0)" data-sdel="${escHtml(s.name)}" style="color:var(--bad)">删除</a>
        </span>
      </div>
      <div style="display:flex;gap:12px;flex-wrap:wrap;margin-top:8px">
        ${all.map(id=>`<label style="font-size:12.5px;display:inline-flex;align-items:center;gap:4px">
          <input type="checkbox" data-suite="${escHtml(s.name)}" value="${escHtml(id)}" ${s.tasks.includes(id)?"checked":""}>${escHtml(id)}</label>`).join("")||'<span class="mut">暂无任务可挂载</span>'}
      </div>
      <button data-sv="${escHtml(s.name)}" style="margin-top:8px">保存成员与描述</button>
    </div>`).join("")||'<span class="mut">无套件定义，请在下方创建。</span>';
}
$("suiteMgrList").addEventListener("click",async e=>{
  const sv=e.target.closest("button[data-sv]");
  const rn=e.target.closest("a[data-sren]");
  const dl=e.target.closest("a[data-sdel]");
  if(sv){
    const name=sv.dataset.sv;
    const tasks=[...document.querySelectorAll(`input[data-suite="${name}"]:checked`)].map(x=>x.value);
    const desc=(document.querySelector(`input[data-sdesc="${name}"]`)||{}).value||"";
    const r=await fetch("/api/testsuites",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({action:"save",name,desc,tasks})});
    const d=await r.json();
    if(d.ok) loadMgr(); else alert("保存失败: "+(d.error||r.status));
  }else if(rn){
    const name=rn.dataset.sren;
    const nn=prompt("套件「"+name+"」改名（小写字母开头）：",name);
    if(!nn||nn===name) return;
    const r=await fetch("/api/testsuites",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({action:"rename",name,new_name:nn.trim()})});
    const d=await r.json();
    if(d.ok) loadMgr(); else alert("改名失败: "+(d.error||r.status));
  }else if(dl){
    const name=dl.dataset.sdel;
    if(!confirm("删除套件「"+name+"」？任务本身不受影响，历史报告保留。")) return;
    const r=await fetch("/api/testsuites",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({action:"delete",name})});
    const d=await r.json();
    if(d.ok) loadMgr(); else alert("删除失败: "+(d.error||r.status));
  }
});
$("nsCreate").onclick=async()=>{
  $("nsMsg").textContent="";
  const r=await fetch("/api/testsuites",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({action:"create",name:$("nsName").value.trim(),desc:$("nsDesc").value.trim(),tasks:[]})});
  const d=await r.json();
  if(d.ok){ $("nsName").value=""; $("nsDesc").value=""; loadMgr(); }
  else $("nsMsg").textContent=d.error||("创建失败 HTTP "+r.status);
};

/* ---- 批次3：单题试跑 ---- */
let DR_TIMER=null;
function jvalShort(j){
  if(j==null) return "";
  if(j===true) return "true";
  if(Array.isArray(j)) return j.join(",");
  const s=String(j);
  return s.length>80?s.slice(0,80)+"…":s;
}
$("dryClose").onclick=()=>{ if(DR_TIMER){clearInterval(DR_TIMER);DR_TIMER=null;} $("dryPanel").hidden=true; };
async function openDry(id){
  const t=(MGR.tasks.find(x=>x.id===id)||{});
  $("dryTitle").textContent="单题试跑 · "+id+(t.name?("（"+t.name+"）"):"");
  $("dryBadge").innerHTML='<span style="color:var(--mut)">发起中…</span>';
  $("dryElapsed").textContent="";
  $("dryJudgeRows").innerHTML='<tr><td colspan="3" class="mut">提交编排器中…</td></tr>';
  $("dryMeta").textContent=""; $("dryAns").textContent="";
  DR_ID=id;
  CRIT={id:id,items:[]};
  $("critHint").textContent=""; $("critRows").innerHTML='<tr><td colspan="5" class="mut">试跑完成后自动起草</td></tr>';
  $("stabBody").innerHTML=""; $("stabHint").textContent="";
  $("stabRun").disabled=false; $("stabCancel").hidden=true;
  $("dryPanel").hidden=false;
  $("dryPanel").scrollIntoView({behavior:"smooth",block:"start"});
  let d,r;
  try{
    r=await fetch("/api/testsets/dryrun",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id})});
    d=await r.json();
  }catch(e){ dryFail("请求异常: "+e); return; }
  if(!d.ok){ dryFail(d.error||("HTTP "+r.status)); return; }
  $("dryBadge").innerHTML='<span style="color:#1e5eff;font-weight:600">运行中…</span>';
  if(DR_TIMER) clearInterval(DR_TIMER);
  DR_TIMER=setInterval(pollDry,1500);
  pollDry();
}
function dryFail(msg){
  $("dryBadge").innerHTML='<span style="color:var(--bad);font-weight:600">无法发起</span>';
  $("dryJudgeRows").innerHTML='<tr><td colspan="3" style="color:var(--bad)">'+escHtml(msg)+"</td></tr>";
  if(DR_TIMER){clearInterval(DR_TIMER);DR_TIMER=null;}
}
async function pollDry(){
  let s;
  try{ s=await (await fetch("/api/testsets/dryrun/state")).json(); }
  catch(e){ return; }
  if(s.status==="running"){
    $("dryElapsed").textContent="已运行 "+(s.elapsed||0)+"s（超时上限 "+(s.timeout||300)+"s）";
    return;
  }
  if(DR_TIMER){clearInterval(DR_TIMER);DR_TIMER=null;}
  if(s.status==="error"){ dryFail(s.error||"试跑异常"); return; }
  const pass=!!s.passed;
  $("dryBadge").innerHTML=pass
    ?'<span style="color:#12b76a;font-weight:600">✓ 通过</span>'
    :'<span style="color:var(--bad);font-weight:600">✗ 未通过</span>';
  $("dryElapsed").textContent="墙钟 "+s.wall+"s";
  $("dryJudgeRows").innerHTML=(s.judges||[]).map(j=>`<tr>
    <td>${j.pass?'<span style="color:#12b76a;font-weight:600">✓</span>':(j.soft?'<span style="color:#b45309;font-weight:600">⚠</span>':'<span style="color:var(--bad);font-weight:600">✗</span>')}</td>
    <td>${escHtml(KIND_LABEL[j.kind]||j.kind)}</td>
    <td style="font-size:12.5px">${escHtml(j.detail||"")}</td>
  </tr>`).join("")||'<tr><td colspan="3" class="mut">无判据</td></tr>';
  const parts=[];
  if(s.error) parts.push('<span style="color:var(--bad)">提交异常: '+escHtml(s.error)+"</span>");
  parts.push("LLM "+(s.llm_sec??"-")+"s · 工具 "+(s.tool_sec??"-")+"s · "+(s.turns??"-")+" 轮");
  parts.push("调用工具: "+escHtml(((s.tools||[]).join("、"))||"无"));
  parts.push("命中 skill: "+escHtml(((s.skills||[]).join("、"))||"无"));
  parts.push("隔离 user_id: <code>"+escHtml(s.user_id||"-")+"</code>");
  $("dryMeta").innerHTML=parts.join("　|　");
  $("dryAns").textContent=s.answer_head||"（空）";
  if(DR_ID) loadCrit(DR_ID);
}

/* ---- 4.2c-2：判据草稿 ---- */
let DR_ID=null, CRIT={id:null,items:[]};
function escAttr(x){ return String(x==null?"":x).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;"); }
function critParamText(it){
  if(it.kind==="answer_structure"){
    const o={check:it.check||"count"};
    ["pattern","levels","min_each","rows","cols","min","max","count","prefix","value"].forEach(k=>{ if(it[k]!==undefined&&it[k]!==null) o[k]=it[k]; });
    return JSON.stringify(o);
  }
  const v=it.value;
  if(Array.isArray(v)) return v.join(", ");
  return v==null?"":String(v);
}
function renderCrit(){
  const hint=$("critHint");
  if(!CRIT.items.length){ $("critRows").innerHTML='<tr><td colspan="5" class="mut">没有可起草的判据（试跑档案里没提取到候选）</td></tr>'; return; }
  $("critRows").innerHTML=CRIT.items.map((it,i)=>{
    const conf=Math.round((it.confidence||0)*100);
    const color=conf>=70?"#12b76a":(conf>=45?"#b45309":"var(--bad)");
    const checked=conf>=70?" checked":"";
    return '<tr>'
      +'<td><input type="checkbox" class="crit-ck" data-i="'+i+'"'+checked+'></td>'
      +'<td>'+escHtml(KIND_LABEL[it.kind]||it.kind)+'</td>'
      +'<td><input type="text" class="crit-p" data-i="'+i+'" value="'+escAttr(critParamText(it))+'" style="width:100%;font-size:12.5px;font-family:Consolas,monospace"></td>'
      +'<td><span style="color:'+color+';font-weight:600">'+conf+'%</span></td>'
      +'<td style="font-size:12px;color:var(--mut)">'+escHtml((it.source||"")+(it.why?(" · "+it.why):""))+'</td>'
      +'</tr>';
  }).join("");
}
async function loadCrit(id){
  CRIT={id:id,items:[]};
  $("critHint").textContent="";
  $("critRows").innerHTML='<tr><td colspan="5" class="mut">起草中…</td></tr>';
  let d;
  try{ d=await (await fetch("/api/criteria?id="+encodeURIComponent(id),{cache:"no-store"})).json(); }
  catch(e){ $("critRows").innerHTML='<tr><td colspan="5" style="color:var(--bad)">'+escHtml("起草失败: "+e)+'</td></tr>'; return; }
  if(!d.ok){ $("critRows").innerHTML='<tr><td colspan="5" style="color:var(--bad)">'+escHtml(d.error||"起草失败")+'</td></tr>'; return; }
  CRIT.items=d.items||[];
  const n=(d.runs&&d.runs.n)||0;
  $("critHint").textContent=(n?("基于 "+n+" 次试跑"+(d.n_trace?("（含轨迹 "+d.n_trace+" 次）"):"")):"")+(d.msg?("　"+d.msg):"");
  renderCrit();
}
$("critReload").onclick=()=>{ if(DR_ID) loadCrit(DR_ID); };
$("critApply").onclick=async()=>{
  const items=[];
  document.querySelectorAll(".crit-ck:checked").forEach(ck=>{
    const i=+ck.dataset.i;
    const it=JSON.parse(JSON.stringify(CRIT.items[i]||{}));
    const el=document.querySelector('.crit-p[data-i="'+i+'"]');
    it.text=el?el.value:"";
    items.push(it);
  });
  if(!items.length){ $("critHint").textContent="请先勾选要并入的判据"; return; }
  $("critApply").disabled=true;
  $("critHint").textContent="提交中…";
  let d;
  try{
    d=await (await fetch("/api/criteria/apply",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id:CRIT.id,items:items})})).json();
  }catch(e){ d={ok:false,error:String(e)}; }
  $("critApply").disabled=false;
  if(!d.ok){ $("critHint").textContent="失败: "+(d.error||""); return; }
  $("critHint").textContent=d.msg||"已并入";
  await loadCrit(CRIT.id);
  if(typeof loadMgr==="function") loadMgr();
};

/* ---- 4.2c-2：稳定性检测 ---- */
let ST_TIMER=null;
const ST_VERDICT={stable:["稳定","#12b76a"],unstable:["可能不稳定","#b45309"],
                  always_fail:["恒不过","var(--bad)"],incomplete:["不可比","var(--mut)"]};
function renderStab(s){
  const r=s.result||{};
  const vm=ST_VERDICT[r.verdict]||[r.verdict||"-","var(--mut)"];
  const cnt=r.counts||{};
  const cntTxt=Object.keys(ST_VERDICT).filter(k=>cnt[k]).map(k=>ST_VERDICT[k][0]+" "+cnt[k]).join(" · ");
  let h='<div style="font-size:12.5px;margin-bottom:6px">连跑 '+r.n_runs+' 次 · 判据 '+r.n_judges+' 条 · 结论：'
    +'<b style="color:'+vm[1]+'">'+vm[0]+'</b>'
    +(cntTxt?('（'+escHtml(cntTxt)+'）'):'')
    +(s.peakable?'　<span style="color:#12b76a">✓ 可计入基线门禁</span>':'　<span class="mut">（不进基线门禁）</span>')+'</div>';
  h+='<table><thead><tr><th style="width:96px">判定</th><th style="width:170px">判据</th><th style="width:110px">通过序列</th><th>最近一次明细</th></tr></thead><tbody>';
  h+=(r.rows||[]).map(x=>{
    const v=ST_VERDICT[x.verdict]||[x.verdict,"var(--mut)"];
    const last=(x.details||[]).slice(-1)[0]||"";
    return '<tr><td style="color:'+v[1]+';font-weight:600">'+v[0]+'</td>'
      +'<td>'+escHtml(KIND_LABEL[x.kind]||x.kind)+'</td>'
      +'<td style="font-family:Consolas,monospace;letter-spacing:2px">'+escHtml((x.marks||[]).join(""))+'</td>'
      +'<td style="font-size:12px">'+escHtml(last)+'</td></tr>';
  }).join("")||'<tr><td colspan="4" class="mut">该题还没有判据</td></tr>';
  h+='</tbody></table>';
  h+='<div style="margin-top:6px;font-size:12px;color:var(--mut)">每次运行：'
    +(r.runs||[]).map(x=>escHtml((x.ts||"")+" "+(x.passed?"✓":"✗")+" "+x.wall+"s")).join("　|　")+'</div>';
  $("stabBody").innerHTML=h;
}
async function pollStab(){
  let s;
  try{ s=await (await fetch("/api/stability/state",{cache:"no-store"})).json(); }catch(e){ return; }
  if(s.status==="running"){ $("stabHint").textContent=(s.step||"运行中…"); return; }
  if(ST_TIMER){clearInterval(ST_TIMER);ST_TIMER=null;}
  $("stabRun").disabled=false; $("stabCancel").hidden=true;
  if(s.status==="error"){ $("stabHint").textContent="失败: "+(s.error||""); return; }
  if(s.status!=="done"){ $("stabHint").textContent=""; return; }
  $("stabHint").textContent="完成于 "+(s.started||"");
  renderStab(s);
  if(DR_ID) loadCrit(DR_ID);
}
$("stabRun").onclick=async()=>{
  if(!DR_ID) return;
  $("stabRun").disabled=true; $("stabCancel").hidden=false;
  $("stabHint").textContent="发起中…";
  $("stabBody").innerHTML="";
  let d;
  try{
    d=await (await fetch("/api/stability",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id:DR_ID,times:3})})).json();
  }catch(e){ d={ok:false,error:String(e)}; }
  if(!d.ok){ $("stabRun").disabled=false; $("stabCancel").hidden=true; $("stabHint").textContent=d.error||"发起失败"; return; }
  if(ST_TIMER) clearInterval(ST_TIMER);
  ST_TIMER=setInterval(pollStab,2500);
  pollStab();
};
$("stabCancel").onclick=async()=>{
  try{ await fetch("/api/stability/cancel",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"}); }catch(e){}
  $("stabHint").textContent="正在取消（当前这一次跑完即停）…";
};

/* ---- 批次2：导入导出 ---- */
let IMP={content:null,fmt:null};
function renderExpSel(){
  $("expSel").innerHTML=MGR.tasks.map(t=>`<label style="font-size:12.5px;display:inline-flex;align-items:center;gap:4px">
    <input type="checkbox" class="exp-ck" value="${escHtml(t.id)}" checked>${escHtml(t.id)}</label>`).join("")
    ||'<span class="mut">暂无任务</span>';
}
$("expScope").onchange=e=>{ $("expSel").hidden=(e.target.value!=="sel"); };
function dlFile(url,name){
  fetch(url).then(async r=>{
    if(!r.ok){ const d=await r.json().catch(()=>({})); throw new Error(d.error||("HTTP "+r.status)); }
    return r.blob();
  }).then(b=>{
    const a=document.createElement("a");
    a.href=URL.createObjectURL(b); a.download=name;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(()=>URL.revokeObjectURL(a.href),4000);
  }).catch(e=>alert("导出失败: "+e.message));
}
function expIds(){
  if($("expScope").value!=="sel") return "";
  return [...document.querySelectorAll(".exp-ck:checked")].map(x=>x.value).join(",");
}
$("expJson").onclick=()=>{ const i=expIds();
  dlFile("/api/testtasks/export.json"+(i?"?ids="+encodeURIComponent(i):""),"testtasks_export.json"); };
$("expCsv").onclick=()=>{ const i=expIds();
  dlFile("/api/testtasks/export.csv"+(i?"?ids="+encodeURIComponent(i):""),"testtasks_export.csv"); };
$("expTpl").onclick=()=>dlFile("/api/testtasks/export/template.csv","testtasks_template.csv");

$("impParse").onclick=async()=>{
  $("impMsg").textContent=""; $("impPrevWrap").hidden=true; $("impSum").textContent="";
  const f=$("impFile").files[0];
  if(!f){ $("impMsg").textContent="请先选择 .json 或 .csv 文件"; return; }
  const text=await f.text();
  if(text.length>4*1024*1024){ $("impMsg").textContent="文件超过 4MB 上限"; return; }
  let r,d;
  try{
    r=await fetch("/api/testsets/import",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({content:text})});
    d=await r.json();
  }catch(e){ $("impMsg").textContent="请求异常: "+e; return; }
  if(!d.ok){ $("impMsg").textContent=d.error||("解析失败 HTTP "+r.status); return; }
  IMP={content:text,fmt:d.format};
  const badge=s=>s==="new"?'<span style="color:#12b76a;font-weight:600">新增</span>'
    :(s==="update"||s==="merge")?'<span style="color:#b45309;font-weight:600">覆盖/合并</span>'
    :'<span style="color:var(--bad);font-weight:600">错误</span>';
  $("impSum").innerHTML=`解析成功（${escHtml(d.format.toUpperCase())}）：新增 <b>${d.n_new}</b> · 覆盖 <b>${d.n_update}</b> · 错误 <b style="color:var(--bad)">${d.n_error}</b>`;
  $("impRows").innerHTML=d.rows.map(r=>`<tr>
    <td>${badge(r.status)}</td><td class="mono">${escHtml(r.id)||"—"}</td><td>${escHtml(r.name)}</td>
    <td class="mut">${escHtml(r.level)} / ${escHtml(r.type)}</td>
    <td class="mut" style="font-size:12px">${escHtml(r.query)||"—"}</td>
    <td class="mut">${r.n_judge??0}</td>
    <td style="font-size:12px;${r.status==="error"?"color:var(--bad)":"color:var(--mut)"}">${escHtml(r.error)||"—"}</td>
  </tr>`).join("")||'<tr><td colspan="7" class="mut">无任务行</td></tr>';
  $("impSuites").innerHTML=d.suites.length
    ?("随导入的套件："+d.suites.map(s=>`<b>${escHtml(s.name)}</b>（${s.n_tasks} 道，${s.status==="merge"?"合并成员":"新建"}）`).join("、"))
    :"";
  $("impCommit").disabled=(d.n_new+d.n_update===0);
  $("impPrevWrap").hidden=false;
};
$("impCommit").onclick=async()=>{
  if(!IMP.content) return;
  if(!confirm("确认导入？校验通过的条目将写盘，同 ID 覆盖更新。")) return;
  $("impCommit").disabled=true;
  let d,r;
  try{
    r=await fetch("/api/testsets/import_commit",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({content:IMP.content,format:IMP.fmt})});
    d=await r.json();
  }catch(e){ $("impCommit").disabled=false; alert("请求异常: "+e); return; }
  $("impCommit").disabled=false;
  if(!d.ok){ alert("导入失败: "+(d.error||("HTTP "+r.status))); return; }
  const sk=d.skipped||[];
  let msg="导入完成：写入 "+d.written.length+" 道，跳过 "+sk.length+" 条";
  if(sk.length) msg+="\n"+sk.slice(0,5).map(x=>x.id+": "+x.reason).join("\n");
  if(d.suites_merged) msg+="\n套件写入/合并 "+d.suites_merged+" 个";
  alert(msg);
  $("impPrevWrap").hidden=true; $("impFile").value=""; $("impSum").textContent="";
  loadMgr();
};

/* ---- 初始化 ---- */
loadMgr();
</script>"""

TS_HTML = _page_shell("测试集管理", "testsets", TS_BODY)


def http_probe(url, timeout=4):
    """返回 (ok, detail)。任何 HTTP 应答视为服务在监听。"""
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return True, "HTTP %d" % r.status
    except Exception as e:
        msg = str(e)
        m = re.search(r"HTTP Error (\d+)", msg)
        if m:  # 4xx/5xx 也说明端口活着
            return True, "HTTP %s" % m.group(1)
        return False, msg[:60]


def tcp_probe(host, port, timeout=3):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, "TCP OK"
    except Exception as e:
        return False, str(e)[:60]


def prom_query(expr):
    try:
        u = "%s/api/v1/query?query=%s" % (PROM, urllib.parse.quote(expr))
        with urllib.request.urlopen(u, timeout=5) as r:
            d = json.loads(r.read().decode())
        out = {}
        for it in d.get("data", {}).get("result", []):
            inst = it["metric"].get("instance", "")
            ip = inst.split(":")[0]
            out[ip] = float(it["value"][1])
        return out
    except Exception:
        return {}




_TSUM = {"ts": 0, "data": None}


def home_test_summary():
    """首页测试汇总：题目/套件/类型分布 + 累计执行与通过率 + 最近 5 次（60s 缓存）"""
    now = time.time()
    if _TSUM["data"] and now - _TSUM["ts"] < 60:
        return _TSUM["data"]
    import glob as _g
    try:
        tasks, _refs, suites = _tt_scan()
        tdist = {}
        for t in tasks:
            ty = t.get("type") or "other"
            tdist[ty] = tdist.get(ty, 0) + 1
    except Exception:
        tasks, suites, tdist = [], [], {}
    files = (_g.glob("/opt/agentstack/tasks/reports/*.json")
             + _g.glob("/opt/agentstack/reports_archive_v37/*.json"))
    total = passed = 0
    recent = []
    for f in files:
        try:
            d = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        p = int(d.get("pass") or 0)
        t = int(d.get("total") or 0)
        total += t
        passed += p
        recent.append({"suite": d.get("suite") or "-", "started": d.get("started") or "",
                       "pass": p, "total": t})
    recent.sort(key=lambda x: x["started"], reverse=True)
    out = {"task_count": len(tasks), "suite_count": len(suites), "type_dist": tdist,
           "report_count": len(files), "total_cases": total, "passed_cases": passed,
           "pass_rate": round(passed * 100.0 / total, 1) if total else 0.0,
           "recent": recent[:10]}
    _TSUM.update(ts=now, data=out)
    return out


def prom_range(expr, label="instance", window=21600, step=60):
    """range 查询；返回 (series{key:[v]}, ts[unix 秒]) —— v3.8 效果调整三（6h/60s + 时间轴）"""
    try:
        import urllib.parse
        end = int(time.time())
        u = ("%s/api/v1/query_range?query=%s&start=%d&end=%d&step=%d"
             % (PROM, urllib.parse.quote(expr), end - window, end, step))
        with urllib.request.urlopen(u, timeout=8) as r:
            d = json.loads(r.read().decode())
        out = {}
        ts = []
        for it in d.get("data", {}).get("result", []):
            k = it["metric"].get(label, "")
            if label == "instance":
                k = k.split(":")[0]
            out[k] = [round(float(v), 1) for _, v in it["values"]]
            if not ts:
                ts = [int(t) for t, _ in it["values"]]
        return out, ts
    except Exception:
        return {}, []


# ---------------- v3.55 产物读取（沙箱工作区，跨节点） ----------------
SBX_WORKSPACE = "/opt/agentstack/workspace"
_ART_EXT = (".pptx", ".html", ".htm", ".docx", ".xlsx", ".pdf", ".md", ".txt",
            ".csv", ".png", ".jpg", ".jpeg", ".svg", ".json", ".zip")
_SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "StrictHostKeyChecking=no"]


def _sandbox_target():
    """沙箱工作区取用方式：返回 (mode, node, root)。

    mode = "local"  → 直接用本机路径
    mode = "ssh"    → 需 ssh node 执行
    沙箱节点由 role=sandbox 的节点名决定；节点名不在 SSH 配置里时退回 sandbox_ip。
    """
    node = _N_SBX.get("name") or ""
    ip = _TOPO.get("sandbox_ip") or ""
    # v3.7：conf 的 sandbox_url 是沙箱真源（D9b 起组件登记），优先于拓扑推断
    try:
        import configparser as _cp
        _c = _cp.ConfigParser()
        _c.read(CONF_PATH, encoding="utf-8")
        _u = (_c.get("orchestrator", "sandbox_url", fallback="")
              or _c.get("sandbox", "sandbox_url", fallback=""))
        if _u:
            _u = _u.split(",")[0].strip()  # v3.7：多端点时产物 API 取首个（NFS 共享保证数据一致）
            _h = urllib.parse.urlsplit(_u).hostname or ""
            if _h and _h != ip:
                ip = _h
    except Exception:
        pass
    if not node or node in ("sandbox", "sandbox-node"):
        node = ""
    # v3.55 fix11：**沙箱节点就是本机时直接 local**（all-in-one）。
    # 此前先 _ssh_probe(node) 失败再 _ssh_probe(ip)，而 ssh 到本机 IP 是成立的
    # → 被误判为 "ssh" 模式 → 每次列举/下载都白绕一圈 ssh 自己。
    if not ip or ip == SELF_IP:
        return ("local", "本机", SBX_WORKSPACE)
    rc, _, _ = _ssh_probe(node)
    if rc == 0:
        return ("ssh", node, SBX_WORKSPACE)
    rc2, _, _ = _ssh_probe(ip)
    if rc2 == 0:
        return ("ssh", ip, SBX_WORKSPACE)
    return ("local", node or "本机", SBX_WORKSPACE)


def _ssh_probe(target):
    try:
        r = subprocess.run(["ssh"] + _SSH_OPTS + [target, "echo ok"],
                           capture_output=True, text=True, timeout=10)
        return (r.returncode, r.stdout, r.stderr)
    except Exception:
        return (-1, "", "")


_ART_SKIP_DIR = ("office", "long", "security", "merge", "rename", "template",
                  "validate", "csv", "xlsx", "kb", "docx", "__pycache__")
_ART_EXT_RE = "pptx|html|htm|docx|xlsx|pdf|md|txt|csv|png|jpg|jpeg|svg|json|zip"


def _artifact_sh(root):
    """构造产物列举脚本：root 下的文件 + 各一级子目录内的文件。

    v3.55 fix4：
      - 不用 `case "$x" in a|b|c`（bash case 分支不支持 | 分隔模式，实测 rc=2 语法错误）。
      - 不用 find -printf（%s 会被 Python 格式化吃掉；反斜杠经传输层层剥离）。
      - 子目录用 `find <dir> -maxdepth 1 -name '*.ext'` 逐个目录取全路径，
        不带 -printf，故无 % 冲突；引号全部在单引号内，变量在双引号内正常展开。
    """
    exts = " -o ".join("-name '*." + e + "'" for e in _ART_EXT_RE.split("|"))
    return (
        "cd " + root + " 2>/dev/null || exit 0; "
        "{ ls -1A | while IFS= read -r f; do echo \"$f\"; done; "
        "  for d in */; do find \"$d\" -maxdepth 1 -type f \\( " + exts + " \\) 2>/dev/null; done; "
        "} "
        "| while IFS= read -r f; do "
        "echo \"$(stat -c %Y \"$f\" 2>/dev/null || echo 0)|$(stat -c %s \"$f\" 2>/dev/null || echo 0)|$f\"; "
        "done | sort -rn | head -60"
    )


def list_artifacts(user=None):
    """列出沙箱工作区的文档类产物（两层目录，按修改时间倒序取 60 个）。
    v3.7：按登录用户取各自子树 <root>/u_{user}；未登录调用方保持旧根（CLI 兼容）。"""
    mode, node, root = _sandbox_target()
    if user:
        root = root.rstrip("/") + "/u_" + str(user)
    sh = _artifact_sh(root)

    # v3.7：ssh 通道脚本改 base64 传输（多层引号转义易碎，实测 legacy 二级列表丢失）
    import base64 as _b64
    if mode != "local":
        sh = "echo " + _b64.b64encode(sh.encode()).decode() + " | base64 -d | bash"
    if mode == "local":
        try:
            r = subprocess.run(["bash", "-c", sh], capture_output=True, text=True, timeout=40)
            lines = [l for l in r.stdout.splitlines() if l.strip()]
        except Exception:
            lines = []
    else:
        try:
            r = subprocess.run(["ssh"] + _SSH_OPTS + [node, sh],
                               capture_output=True, text=True, timeout=60)
            lines = [l for l in r.stdout.splitlines() if l.strip()] if r.returncode == 0 else []
        except Exception:
            lines = []

    out = []
    for ln in lines:
        parts = ln.split("|")
        if len(parts) < 3:
            continue
        ts, size, rel = parts[0], parts[1], parts[2]
        try:
            sz = int(float(size))
        except ValueError:
            sz = 0
        try:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))
        except ValueError:
            when = ""
        rel = rel.lstrip("./")
        head = rel.split("/")[0]
        if head in _ART_SKIP_DIR:          # 跳过测试语料目录，只留 Agent 产物
            continue
        out.append({"rel": rel, "name": os.path.basename(rel), "size": sz, "mtime": when})
    return {"where": node if mode == "ssh" else "本机", "mode": mode, "root": root, "items": out}


def read_artifact(rel, user=None):
    """读单个产物字节。严格限制在沙箱工作区内（防路径穿越）。
    v3.7：user 存在时根收窄为其子树。

    v3.55 fix5：**不能用本机 os.path.isfile 判断文件是否存在**。
    产物在远端沙箱节点（跨节点经 ssh 取回），本机自然没有该文件 → 会恒返回 404。
    故：路径合法性只做字符串级校验（归一化后必须落在 root 之下，防 ../ 穿越），
    存在性交给实际读取通道判定（local 用 isfile；ssh 用 base64 退出码）。
    """
    mode, node, root = _sandbox_target()
    if user:
        root = root.rstrip("/") + "/u_" + str(user)
    rroot = os.path.realpath(root)
    rel = (rel or "").lstrip("/")
    if not rel:
        raise ValueError("路径不合法")
    target = os.path.realpath(os.path.join(rroot, rel))
    if not target.startswith(rroot + os.sep):
        raise ValueError("路径不合法")
    if mode == "local":
        if not os.path.isfile(target):
            raise FileNotFoundError(rel)
        return open(target, "rb").read()
    # 远端：用 base64 回传（产物均为 MB 级，可接受）
    cmd = "base64 -w0 {t}".replace("{t}", shlex.quote(target))
    r = subprocess.run(["ssh"] + _SSH_OPTS + [node, cmd],
                       capture_output=True, timeout=120)
    if r.returncode != 0:
        raise IOError("远端读取失败: %s" % (r.stderr or "")[-120:])
    import base64 as _b64
    return _b64.b64decode(r.stdout.strip())


def delete_artifact(rel, user=None):
    """删除单个产物。与 read_artifact 同级的路径安全校验（防穿越 + 限本人工作区）。
    v3.8：控制台产物面板删除按钮后端。"""
    mode, node, root = _sandbox_target()
    if user:
        root = root.rstrip("/") + "/u_" + str(user)
    rroot = os.path.realpath(root)
    rel = (rel or "").lstrip("/")
    if not rel or rel in (".", ".."):
        raise ValueError("路径不合法")
    target = os.path.realpath(os.path.join(rroot, rel))
    if not target.startswith(rroot + os.sep):
        raise ValueError("路径不合法")
    if mode == "local":
        if not os.path.isfile(target):
            raise FileNotFoundError(rel)
        os.remove(target)
        return
    cmd = "rm -f -- " + shlex.quote(target) + " && [ ! -e " + shlex.quote(target) + " ]"
    r = subprocess.run(["ssh"] + _SSH_OPTS + [node, cmd],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise IOError("远端删除失败: %s" % (r.stderr or "")[-120:])

def containers_of(node_name, node_ip=None):
    """列某节点的运行中容器。

    v3.55：all-in-one 单机的节点名（orch-01 等）是逻辑名，不在 ~/.ssh/config 里，
    `ssh orch-01` 报 "Could not resolve hostname" → 返回 None → 首页容器数显示 0。
    故当 node_ip == SELF_IP（本机）时直接本地执行 docker ps，不走 ssh。
    多机集群路径保持原样（节点名可解析）。
    """
    if node_ip and node_ip == SELF_IP:
        try:
            r = subprocess.run(["docker", "ps", "--format", "{{.Names}}"],
                               capture_output=True, text=True, timeout=8)
            if r.returncode == 0:
                return [l for l in r.stdout.splitlines() if l.strip()]
            return None
        except Exception:
            return None
    try:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4",
                            node_name, "docker ps --format '{{.Names}}' 2>/dev/null"],
                           capture_output=True, text=True, timeout=8)
        if r.returncode == 0:
            names = [l for l in r.stdout.splitlines() if l.strip()]
            return names
        return None
    except Exception:
        return None


# ---------------- Langfuse SSO 免登录代理（v0.3） ----------------
# 原理：HTTP cookie 的作用域是 host+path，不区分端口。
# 1) /lf-autologin：Portal 后端模拟 Langfuse NextAuth credentials 登录，
#    拿到 next-auth.session-token 后以 Set-Cookie 发给浏览器（落在门户 host 下），
#    随后 302 到 /lf/ —— 用户在 /lf/* 上访问 Langfuse 时自动携带会话。
# 2) /lf/*：反向代理到观测节点:3000，转发请求时保留原始 Host（NextAuth origin 校验需要），
#    响应中的 Set-Cookie 剥掉 Domain/Secure、Location 与页面内绝对地址改写为 /lf 前缀。

_LF_REQ_HEADERS = ("accept", "accept-language", "content-type", "user-agent",
                   "origin", "referer", "x-requested-with", "cookie", "authorization")
_LF_RESP_SKIP = {"connection", "keep-alive", "transfer-encoding", "upgrade",
                 "content-encoding", "content-length", "set-cookie", "location",
                 "proxy-authenticate", "proxy-authorization", "te", "trailer"}


def _lf_sso_conf():
    """从集中配置 /etc/agentstack/agentstack.conf [langfuse] 段读 SSO 凭据。"""
    try:
        import configparser
        cp = configparser.ConfigParser()
        cp.read("/etc/agentstack/agentstack.conf", encoding="utf-8")
        s = cp["langfuse"]
        return {"origin": s.get("origin", LANGFUSE_ORIGIN).rstrip("/"),
                "email": s.get("sso_email", ""),
                "password": s.get("sso_password", "")}
    except Exception:
        return {"origin": LANGFUSE_ORIGIN,
                "email": "admin@agentstack.local",
                "password": "Agentstack@2023"}


_LFC = _lf_sso_conf()
_u = urllib.parse.urlparse(_LFC["origin"])
LF_HOST, LF_PORT = _u.hostname, _u.port or 80
LF_PREFIX = "/lf"
# Langfuse 同构代理端口（控制节点上多监听一个端口，整站透明代理观测节点:3000。
# 页面挂子路径会导致 Next.js 根相对资源 /_next、/api 落到门户根上，故用独立端口）
LF_PROXY_PORT = int(os.environ.get("LF_PROXY_PORT", "3000"))
LF_PUBLIC = "http://%s:%s" % (SELF_IP, LF_PROXY_PORT)


def lf_sso_login():
    """模拟 Langfuse credentials 登录，成功返回 session-token，失败返回 None。"""
    try:
        conn = http.client.HTTPConnection(LF_HOST, LF_PORT, timeout=10)
        conn.request("GET", "/api/auth/csrf")
        resp = conn.getresponse()
        csrf = json.loads(resp.read().decode())["csrfToken"]
        jar = [c.split(";")[0] for c in (resp.msg.get_all("Set-Cookie") or [])]
        conn.close()
        body = urllib.parse.urlencode({
            "csrfToken": csrf, "email": _LFC["email"], "password": _LFC["password"],
            "callbackUrl": _LFC["origin"] + "/", "json": "true"})
        conn = http.client.HTTPConnection(LF_HOST, LF_PORT, timeout=10)
        conn.request("POST", "/api/auth/callback/credentials", body,
                     {"Content-Type": "application/x-www-form-urlencoded",
                      "Cookie": "; ".join(jar)})
        resp = conn.getresponse()
        resp.read()
        token = None
        for c in (resp.msg.get_all("Set-Cookie") or []):
            if c.startswith("next-auth.session-token="):
                token = c.split(";", 1)[0].split("=", 1)[1]
        conn.close()
        return token
    except Exception:
        return None


# ---------------- LiteLLM UI SSO（v0.5） ----------------
# LiteLLM UI 登录：POST /login（form 编码），成功 303 + Set-Cookie token=<JWT>。
# 后端代填后把会话 cookie 种给浏览器，与前述 cookie 同 host（端口无关）生效。

def _lt_conf():
    """从集中配置 /etc/agentstack/agentstack.conf [litellm] 段读 UI 凭据。

    v4.1：删掉 `Change_Me@2026` 兜底。历史上这个默认值既是"能跑"的假象，
    也是所有部署载荷共用的弱口令——脱敏时把它抹掉，SSO 就静默失效且查不出原因。
    现在缺口令就返回空串，由调用方明确判定为"SSO 不可用"。
    """
    try:
        import configparser
        cp = configparser.ConfigParser()
        cp.read("/etc/agentstack/agentstack.conf", encoding="utf-8")
        s = cp["litellm"]
        return {"username": s.get("ui_username", "admin"),
                "password": s.get("ui_password", "")}
    except Exception:
        return {"username": "admin", "password": ""}


_LTC = _lt_conf()


def litellm_sso_login():
    """代填 LiteLLM UI 登录，成功返回剥好 Domain/Secure 的 Set-Cookie 列表，失败 None。"""
    import urllib.error

    if not _LTC.get("password"):
        # v4.1：没有口令就别去猜（以前会拿部署载荷里的默认口令试一次，
        # 401 之后表现成"SSO 偶发失效"，比直接报不可用更难查）
        print("[portal][WARN] 未配置 [litellm] ui_password，LiteLLM SSO 不可用；"
              "跑一次 release/gen_litellm_env.py 可自动生成")
        return None

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None

    try:
        body = urllib.parse.urlencode({"username": _LTC["username"],
                                       "password": _LTC["password"]}).encode()
        req = urllib.request.Request("http://127.0.0.1:4000/login", data=body,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            r = urllib.request.build_opener(_NoRedirect).open(req, timeout=10)
        except urllib.error.HTTPError as e:
            r = e
        r.read()
        if r.status != 303:
            return None
        out = []
        for c in (r.headers.get_all("Set-Cookie") or []):
            parts = [p for p in c.split(";")
                     if not p.strip().lower().startswith(("domain=", "secure"))]
            out.append("; ".join(parts))
        return out or None
    except Exception:
        return None


def _rewrite(data, from_origin, target):
    """把字节流中的上游绝对地址改写为代理侧地址（含协议相对形式）。"""
    origin = from_origin.encode()
    target = target.encode()
    bare = origin.split(b"//")[1]
    data = data.replace(origin, target)
    if target.startswith(b"http"):  # 同构端口模式：协议相对地址指向代理端口
        data = data.replace(b"//" + bare, b"//" + target.split(b"//")[1])
    else:  # 子路径模式
        data = data.replace(b"//" + bare, target)
    return data


# ---------------- 会话级性能指标（v0.2，控制台画布数据源） ----------------

def prom_window(expr, start, end, step=15):
    """窗口 range 查询，返回 {ip: {"avg":x, "max":x, "min":x, "n":n}}。"""
    try:
        u = ("%s/api/v1/query_range?query=%s&start=%d&end=%d&step=%d"
             % (PROM, urllib.parse.quote(expr), int(start), int(end), step))
        with urllib.request.urlopen(u, timeout=10) as r:
            d = json.loads(r.read().decode())
        out = {}
        for it in d.get("data", {}).get("result", []):
            ip = it["metric"].get("instance", "").split(":")[0]
            vals = [float(v) for _, v in it.get("values", [])]
            if not vals:
                continue
            out[ip] = {"avg": round(sum(vals) / len(vals), 1),
                       "max": round(max(vals), 1),
                       "min": round(min(vals), 1),
                       "n": len(vals)}
        return out
    except Exception:
        return {}


def _langfuse_conf():
    """从本机 orchestrator .env 读取 Langfuse 地址与密钥。"""
    conf = {}
    try:
        with open("/opt/agentstack/orchestrator/.env", encoding="utf-8") as f:
            for line in f:
                m = re.match(r"\s*(LANGFUSE_[A-Z_]+)\s*=\s*(.+?)\s*$", line)
                if m:
                    conf[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    except Exception:
        pass
    return conf


def langfuse_window(start, end):
    """窗口内 Langfuse token/延迟聚合。

    v3.8：改直查观测节点 ClickHouse（default.observations）。v2 observations API 的
    fromStartTime 过滤与 dual_write 数据不兼容（恒 0 行，2026-10-18 排障结论），CH 直查
    稳定且快；口径：GENERATION 行的 usage_details 聚合 token，trace 数 = 窗口内去重链路，
    延迟 = GENERATION 行 end-start（秒）。
    """
    import datetime
    ch_host = os.environ.get("LANGFUSE_CH_HOST", "192.0.2.13:8123")
    ch_user = os.environ.get("LANGFUSE_CH_USER", "clickhouse")
    ch_pass = _ch_password()
    ch_proj = os.environ.get("LANGFUSE_CH_PROJECT", "agentstack-main")
    agg = {"traces": 0, "latency_avg": None, "latency_max": None,
           "gen_count": 0, "prompt_tokens": 0, "completion_tokens": 0,
           "total_tokens": 0}
    try:
        s = datetime.datetime.fromtimestamp(int(start), datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        e = datetime.datetime.fromtimestamp(int(end), datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        w = "project_id='%s' AND start_time >= '%s' AND start_time <= '%s'" % (ch_proj, s, e)

        def ch(sql):
            body = (sql + " FORMAT TSVWithNames").encode()
            req = urllib.request.Request("http://%s/" % ch_host, data=body,
                headers={"X-ClickHouse-User": ch_user, "X-ClickHouse-Key": ch_pass,
                         "Content-Type": "text/plain; charset=utf-8"})
            with urllib.request.urlopen(req, timeout=10) as r:
                txt = r.read().decode()
            rows = [l.split("\t") for l in txt.strip().splitlines() if l]
            if len(rows) < 2:
                return []
            head = rows[0]
            return [dict(zip(head, row)) for row in rows[1:]]

        rows = ch("SELECT count() AS n, sum(usage_details['input']) AS pi, "
                  "sum(usage_details['output']) AS po, sum(usage_details['total']) AS pt "
                  "FROM default.observations WHERE type='GENERATION' AND %s" % w)
        if rows:
            r0 = rows[0]
            agg["gen_count"] = int(r0.get("n") or 0)
            agg["prompt_tokens"] = int(r0.get("pi") or 0)
            agg["completion_tokens"] = int(r0.get("po") or 0)
            agg["total_tokens"] = int(r0.get("pt") or 0)
        rows = ch("SELECT countDistinct(trace_id) AS n, "
                  "avg(dateDiff('ms', start_time, end_time)) AS la, "
                  "max(dateDiff('ms', start_time, end_time)) AS lm "
                  "FROM default.observations WHERE type='GENERATION' AND %s" % w)
        if rows:
            r0 = rows[0]
            agg["traces"] = int(r0.get("n") or 0)
            la = r0.get("la")
            lm = r0.get("lm")
            if la not in (None, "", "nan", "\\N"):
                agg["latency_avg"] = round(float(la) / 1000.0, 1)
            if lm not in (None, "", "nan", "\\N"):
                agg["latency_max"] = round(float(lm) / 1000.0, 1)
        return agg
    except Exception:
        return None


def build_session_metrics(start, end):
    """控制台画布用：任务时间窗口内 4 节点 CPU/内存峰值 + Langfuse token 聚合。"""
    end = min(int(end), int(time.time()))  # 不允许查未来
    if end - start < 15:
        start = end - 15
    cpu = prom_window("100 * (1 - avg by (instance) (rate(node_cpu_seconds_total{mode='idle'}[30s])))",
                      start, end)
    mem = prom_window("100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)",
                      start, end)
    name_by_ip = {n["ip"]: n["name"] for n in NODES}
    nodes = {}
    for ip, v in cpu.items():
        nodes.setdefault(name_by_ip.get(ip, ip), {})["cpu"] = v
    for ip, v in mem.items():
        nodes.setdefault(name_by_ip.get(ip, ip), {})["mem"] = v
    return {"nodes": nodes, "langfuse": langfuse_window(start, end),
            "window": {"start": int(start), "end": int(end)}}




def current_llm_endpoint():
    """当前默认推理端点（model_endpoints.is_default），返回 dict 或 None"""
    try:
        r = settings_api.pg_query("SELECT name, model, api_base, api_key FROM model_endpoints "
                                  "WHERE is_default ORDER BY id LIMIT 1")
        rows = r.get("rows") or []
        return rows[0] if rows else None
    except Exception:
        return None


def probe_llm_endpoint(ep):
    """对当前推理端点轻量探活：GET {api_base}/models（2xx/401/403 均视为服务在线）。"""
    import urllib.request as _ur
    base = (ep.get("api_base") or "").rstrip("/")
    url = base + "/models"
    try:
        req = _ur.Request(url, headers={"Authorization": "Bearer %s" % (ep.get("api_key") or "x")})
        with _ur.urlopen(req, timeout=6) as resp:
            code = resp.getcode()
    except _ur.HTTPError as e:
        code = e.code
    except Exception:
        return False, base, 0
    return (200 <= code < 500), base, code


def portal_health():
    """v4.1：门户就绪检查。required: conf 可读 + 编排器 /health/live 可达；optional: prometheus/langfuse。
    任何单检查异常都不抛——健康接口是旁路能力，不能成为新的 500 源。"""
    out = []
    def ch(name, kind, ok, detail, t0):
        out.append({"name": name, "kind": kind, "ok": bool(ok),
                    "latency_ms": int((time.time() - t0) * 1000), "detail": detail})
    # required：conf 可读
    t0 = time.time()
    try:
        with open("/etc/agentstack/agentstack.conf", encoding="utf-8") as _f:
            _f.read(4096)
        ch("conf", "required", True, "conf 可读", t0)
    except Exception as e:
        ch("conf", "required", False, "conf 不可读: %s" % str(e)[:120], t0)
    # required：编排器 /health/live 可达
    t0 = time.time()
    try:
        ok, detail = http_probe("http://127.0.0.1:8000/health/live", timeout=2)
        ch("orchestrator", "required", ok, "orchestrator /health/live → " + str(detail), t0)
    except Exception as e:
        ch("orchestrator", "required", False, "orchestrator 不可达: %s" % str(e)[:120], t0)
    # optional：prometheus
    t0 = time.time()
    try:
        ok, detail = http_probe(PROM.rstrip("/") + "/-/healthy", timeout=2)
        ch("prometheus", "optional", ok, "prometheus → " + str(detail), t0)
    except Exception as e:
        ch("prometheus", "optional", False, "prometheus 不可达: %s" % str(e)[:120], t0)
    # optional：langfuse
    t0 = time.time()
    try:
        ok, detail = http_probe(_TOPO.get("langfuse", "http://127.0.0.1:3000"), timeout=2)
        ch("langfuse", "optional", ok, "langfuse → " + str(detail), t0)
    except Exception as e:
        ch("langfuse", "optional", False, "langfuse 不可达: %s" % str(e)[:120], t0)
    required_fail = [c for c in out if c["kind"] == "required" and not c["ok"]]
    status = "fail" if required_fail else (
        "degraded" if any(c["kind"] == "optional" and not c["ok"] for c in out) else "ok")
    return {"status": status, "component": "portal", "version": RELEASE_VERSION,
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "checks": out}


# ---------------- v4.1：/api/health 聚合 + 出口白名单读写（与 CLI 同一份事实） ----------------
def _portal_health_aggregate():
    """全域聚合（设计 9.5）：把编排器/门户/沙箱的健康明细汇总成 nodes + summary。"""
    nodes = []
    for engine_name, url in (("orchestrator", "http://127.0.0.1:8000/health"),
                             ("portal", "http://127.0.0.1:8200/health"),
                             ("sandbox", "http://127.0.0.1:8100/health")):
        body, status = None, "down"
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                raw = r.read().decode("utf-8", errors="replace")
                body = json.loads(raw)
                status = (body or {}).get("status", "ok")
        except Exception as e:
            status = "down"
            body = {"status": "down", "checks": [],
                    "detail": str(e)[:100]}
        nodes.append({"name": engine_name, "status": status,
                      "checks": (body or {}).get("checks", [])})
    req_fail = sum(1 for n in nodes for c in n["checks"]
                   if c.get("kind") == "required" and not c.get("ok"))
    deg = sum(1 for n in nodes for c in n["checks"]
              if c.get("kind") == "optional" and not c.get("ok"))
    return {"nodes": nodes, "summary": {"required_fail": req_fail, "degraded": deg,
                                        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                                     time.gmtime())}}


def _egress_mode():
    """读 [egress].mode；缺失（存量环境）按 open 处理。"""
    try:
        import configparser as _cp
        cp = _cp.ConfigParser()
        cp.read("/etc/agentstack/agentstack.conf", encoding="utf-8")
        if cp.has_section("egress") and cp.has_option("egress", "mode"):
            return (cp.get("egress", "mode") or "open").strip().lower()
    except Exception:
        pass
    return "open"


def _egress_domains():
    """读出口白名单文件（与 sandbox 组件共用同一份 ACL）。"""
    allow_file = "/etc/agentstack/egress-allow.txt"
    try:
        with open(allow_file, encoding="utf-8") as f:
            return [d.strip() for d in f.read().splitlines()
                    if d.strip() and not d.strip().startswith("#")]
    except Exception:
        return []


def _egress_write(body):
    """写出口模式与白名单。body: {mode?, add?, remove?}。写 conf /engine.ops 同款语义。"""
    moded = (body.get("mode") or "").strip().lower()
    if moded:
        if moded not in ("proxy", "open"):
            raise ValueError("mode 只能是 proxy 或 open")
        _egress_set_mode(moded)
    allow_file = "/etc/agentstack/egress-allow.txt"
    cur = set(_egress_domains())
    for d in body.get("add") or []:
        d = (d or "").strip()
        if d:
            cur.add(d)
    for d in body.get("remove") or []:
        d = (d or "").strip()
        if d:
            cur.discard(d)
    os.makedirs(os.path.dirname(allow_file), exist_ok=True)
    with open(allow_file, "w", encoding="utf-8") as f:
        f.write("\n".join(sorted(cur)) + "\n")
    os.chmod(allow_file, 0o640)
    # 通知出口代理 reload（若在跑）
    try:
        subprocess.run(["docker", "exec", "agent-egress", "kill", "-HUP", "1"],
                       capture_output=True, timeout=5)
    except Exception:
        pass


def _egress_set_mode(mode):
    """写 [egress].mode 到 agentstack.conf（0600）。"""
    import configparser
    conf_path = "/etc/agentstack/agentstack.conf"
    cp = configparser.ConfigParser()
    cp.read(conf_path, encoding="utf-8")
    if not cp.has_section("egress"):
        cp.add_section("egress")
    cp.set("egress", "mode", mode)
    with open(conf_path, "w", encoding="utf-8") as f:
        cp.write(f)
    os.chmod(conf_path, 0o600)


def build_overview():
    up = prom_query("up{job=~'node.*'}")
    cpu = prom_query("100 * (1 - avg by (instance) (rate(node_cpu_seconds_total{mode='idle'}[2m])))")
    mem = prom_query("100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)")
    disk = prom_query("100 * (1 - node_filesystem_avail_bytes{mountpoint='/',fstype!='tmpfs'} / node_filesystem_size_bytes{mountpoint='/',fstype!='tmpfs'})")
    load = prom_query("node_load1")

    # 容器清单（并行 ssh）
    cont = {}
    ths = []
    def _cap(n):
        cont[n["name"]] = containers_of(n["name"], n.get("ip"))
    for n in NODES:
        t = threading.Thread(target=_cap, args=(n,)); t.start(); ths.append(t)
    for t in ths: t.join()

    # 服务健康（并行探测）
    svc_state = {}
    ths = []
    def _probe(s):
        if s["kind"] == "tcp":
            h, p = s["url"].split(":")
            ok, detail = tcp_probe(h, int(p))
        else:
            ok, detail = http_probe(s["url"])
        svc_state[s["key"]] = {"ok": ok, "detail": detail}
    for s in SERVICES:
        t = threading.Thread(target=_probe, args=(s,)); t.start(); ths.append(t)
    for t in ths: t.join()

    nodes = []
    for n in NODES:
        ip = n["ip"]
        nodes.append({
            "name": n["name"], "ip": ip, "role": n["role"], "role_cn": n["role_cn"],
            "comps": n["comps"], "up": up.get(ip) == 1.0,
            "cpu": round(cpu.get(ip, -1), 1), "mem": round(mem.get(ip, -1), 1),
            "disk": round(disk.get(ip, -1), 1), "load": round(load.get(ip, -1), 2),
            "containers": (cont.get(n["name"]) or []),
        })
    svcs = []
    for s in SERVICES:
        st = svc_state.get(s["key"], {"ok": False, "detail": "未探测"})
        svcs.append({"key": s["key"], "name": s["name"], "node": s["node"],
                     "link": s["link"], "ok": st["ok"], "detail": st["detail"]})
    # v3.8：LLM 推理卡跟随 model_endpoints 当前默认端点（切换后 15s 内生效）
    _llm_ep = current_llm_endpoint()
    if _llm_ep:
        ok, base, code = probe_llm_endpoint(_llm_ep)
        svcs.append({"key": "llm", "node": "外部 API", "link": "",
                     "name": "LLM 推理（%s）" % (_llm_ep.get("name") or _llm_ep.get("model") or "?"),
                     "ok": ok,
                     "detail": "%s · %s" % (base, ("HTTP %s" % code) if code else "无响应")})
    else:
        svcs.append({"key": "llm", "node": "外部 API", "link": "",
                     "name": "LLM 推理（未配置）", "ok": False, "detail": "model_endpoints 无默认端点"})
    # v3.55：all-in-one 四个角色节点同 IP，若逐节点累加会把同一批容器重复计 4 次
    # （13 个容器 → 52）。故按 IP 去重：同一 IP 只计一次。
    _seen_ip = set()
    total_cont = 0
    for n in nodes:
        _ip = n.get("ip") or n["name"]
        if _ip in _seen_ip:
            continue
        _seen_ip.add(_ip)
        total_cont += len(n["containers"] or [])
    return {"ts": int(time.time()), "nodes": nodes, "services": svcs,
            "summary": {"svc_up": sum(1 for s in svcs if s["ok"]), "svc_total": len(svcs),
                        "node_up": sum(1 for n in nodes if n["up"]), "node_total": len(nodes),
                        "containers": total_cont},
            "links": ROLE_LINKS}


# ---------------- 测试中心引擎（v0.6：taskrun 库化 + 事件流） ----------------
def _tc_on_event(e):
    """taskrun 事件回调：归一化为事件流条目并维护汇总状态。"""
    e = dict(e)
    kind = e.pop("ev", None)
    if kind == "task_start":
        e["tp"] = e.pop("type", None)  # taskrun 的 type 字段是任务类型，避免覆盖事件名
    ev = {"type": kind}
    ev.update(e)
    if ev["type"] == "task_done":
        rec = ev.get("rec") or {}
        ev = {"type": "task_done", "id": rec.get("id"), "name": rec.get("name"),
              "level": rec.get("level"), "tp": rec.get("type"),
              "passed": rec.get("passed"), "wall": rec.get("wall"),
              "judges": rec.get("judges"), "error": rec.get("error"),
              "answer_head": (rec.get("answer_head") or "")[:160]}
    ev["ts"] = round(time.time(), 1)
    _TC_EVENTS.append(ev)
    if ev["type"] == "suite_start":
        _TC.update(status="running", started=ev["ts"], total=ev.get("total") or 0)
    elif ev["type"] == "suite_done":
        _TC.update(status="done", wall=ev.get("wall") or 0,
                   report=ev.get("report"))
        _TC["pass"] = ev.get("pass") or 0
        _TC["total"] = ev.get("total") or 0


def _tc_runner(target, conc, vusers=0):
    """后台跑测线程：调 taskrun 库函数，事件经 _tc_on_event 入流。"""
    try:
        tasks = taskrun.load_tasks()
        suites = taskrun.load_suites()
        if target in suites:
            ids, label = suites[target]["tasks"], suites[target]["name"]
        elif target in tasks:
            ids, label = [target], target
        else:
            raise ValueError("未知目标: %s" % target)
        taskrun.run_suite(tasks, sorted(ids), label, conc=conc, on_event=_tc_on_event, vusers=vusers)
        if _TC["status"] == "running":  # suite_done 缺失时兜底（不应发生）
            _TC.update(status="done")
        if _TC["pass"] < _TC["total"]:
            _TC["error"] = "套件存在失败任务，详见报告"
    except Exception as e:
        _TC_EVENTS.append({"type": "suite_error", "error": str(e)[:200],
                           "ts": round(time.time(), 1)})
        _TC["status"] = "error"
        _TC["error"] = str(e)[:200]


def _tc_public_state():
    s = dict(_TC)
    s["running"] = s["status"] in ("running", "starting")
    return s


def _tc_start(target, conc, vusers=1):
    """发起跑测。返回 (ok, err)。"""
    try:
        tasks = taskrun.load_tasks()
        suites = taskrun.load_suites()
        if target not in suites and target not in tasks:
            return False, "未知目标: %s（可用套件: %s）" % (target, ", ".join(suites))
    except Exception as e:
        return False, "任务集装载失败: %s" % str(e)[:120]
    with _DR_LOCK:
        if _DR.get("status") == "running":
            return False, "单题试跑进行中（%s），请等试跑结束后再发起跑测" % _DR.get("id")
    with _TC_LOCK:
        if _TC["status"] in ("running", "starting"):
            return False, "已有跑测在进行（%s）" % _TC["suite"]
        _TC.update(status="starting", suite=target, conc=conc, vusers=vusers, started=0,
                   total=0, wall=0, report=None, error=None)
        _TC["pass"] = 0
    del _TC_EVENTS[:]
    global _TC_GEN
    _TC_GEN += 1  # 事件列表被清空，存量 SSE 流的增量游标作废，靠代际号触发快照重发（T4 修复）
    threading.Thread(target=_tc_runner, args=(target, conc, vusers), daemon=True).start()
    return True, None


def _tc_reports():
    """reports/ 目录直读，倒序返回摘要列表。"""
    out = []
    rdir = os.path.join(TASKRUN_DIR, "reports")
    if not os.path.isdir(rdir):
        return out
    for fn in sorted(os.listdir(rdir), reverse=True):
        if not fn.endswith(".json"):
            continue
        try:
            r = json.load(open(os.path.join(rdir, fn), encoding="utf-8"))
            out.append({"file": fn, "suite": r.get("suite"), "pass": r.get("pass"),
                        "total": r.get("total"), "wall": r.get("wall_sec"),
                        "started": r.get("started"),
                        "html": os.path.exists(os.path.join(rdir, "html",
                                                            fn[:-5] + ".html"))})
        except Exception:
            continue
        if len(out) >= 30:
            break
    return out


def _tc_suites():
    """v0.7（T4）：套件预览元数据（任务数/类型/明细）+ 各套件最近一次成绩。"""
    try:
        tasks = taskrun.load_tasks()
        suites = taskrun.load_suites()
        lasts = {}
        for p in _tc_reports():
            key = p.get("suite") or ""
            if key and key not in lasts:
                lasts[key] = p  # _tc_reports 倒序，首个即最新
        out = []
        for sid in sorted(suites):
            s = suites[sid]
            ids = sorted(s.get("tasks") or [])
            types = {}
            items = []
            for tid in ids:
                t = tasks.get(tid) or {}
                tp = t.get("type") or "?"
                types[tp] = types.get(tp, 0) + 1
                items.append({"id": tid, "name": t.get("name") or tid, "type": tp})
            last = lasts.get(sid)
            out.append({"id": sid, "name": s.get("name") or sid,
                        "n_tasks": len(ids), "types": types, "tasks": items,
                        "last": ({"pass": last.get("pass"), "total": last.get("total"),
                                  "wall": last.get("wall"), "started": last.get("started")}
                                 if last else None)})
        return {"suites": out}
    except Exception as e:
        return {"error": str(e)[:120], "suites": []}


def _tc_trend(limit=15):
    """v0.7（T4）：最近 N 份报告的通过率与墙钟趋势（时间正序）。"""
    pts = [{"file": p.get("file"), "suite": p.get("suite"), "pass": p.get("pass"),
            "total": p.get("total"), "wall": p.get("wall"), "started": p.get("started")}
           for p in _tc_reports() if p.get("total")]
    return {"points": pts[:limit][::-1]}


# ---- 测试集管理（v0.8，T5）：任务 CRUD + 套件成员编辑 ----
_TT_KINDS = ["answer_contains", "answer_contains_all", "answer_regex",
             "tool_used", "tool_used_any", "tool_not_used", "skill_hit",
             "sandbox_file_exists",
             "sandbox_file_contains", "sandbox_python", "latency_max",
             "answer_not_contains", "answer_not_regex", "answer_number", "answer_structure", "llm_judge"]
_TT_LEVELS = ("light", "medium", "heavy")
_TT_TYPES_FILE = os.path.join(TASKRUN_DIR, "types.json")


def _tt_types():
    """任务类型清单（v0.9 批次1 受控扩展）：types.json 配置驱动，缺省回退三类型。"""
    try:
        with open(_TT_TYPES_FILE, encoding="utf-8") as f:
            ts = [str(x).strip() for x in json.load(f) if str(x).strip()]
        if ts:
            return ts
    except Exception:
        pass
    return ["tool", "retrieval", "creative"]


def _tt_scan():
    """全量任务 + 各任务所属套件名。"""
    tdir = os.path.join(TASKRUN_DIR, "tasks")
    sdir = os.path.join(TASKRUN_DIR, "suites")
    tasks = []
    for fn in sorted(os.listdir(tdir)):
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(tdir, fn), encoding="utf-8") as f:
                t = json.load(f)
        except Exception:
            continue
        tasks.append(t)
    refs = {}
    suites = []
    for fn in sorted(os.listdir(sdir)):
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(sdir, fn), encoding="utf-8") as f:
                s = json.load(f)
        except Exception:
            continue
        sid = s.get("name") or fn[:-5]
        suites.append({"name": sid, "desc": s.get("desc") or "",
                       "tasks": sorted(s.get("tasks") or [])})
        for tid in (s.get("tasks") or []):
            refs.setdefault(tid, []).append(sid)
    return tasks, refs, suites


def _tt_normalize(t, orig_id=None):
    """校验并规整任务 JSON，返回 (clean, err)。"""
    if not isinstance(t, dict):
        return None, "任务必须是 JSON 对象"
    tid = str(t.get("id") or "").strip()
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,39}$", tid):
        return None, "任务ID需 2~40 位字母/数字/连字符/下划线，字母或数字开头"
    tdir = os.path.join(TASKRUN_DIR, "tasks")
    fp = os.path.join(tdir, tid + ".json")
    if os.path.isfile(fp) and orig_id != tid:
        return None, "任务ID %s 已存在" % tid
    if orig_id and orig_id != tid and os.path.isfile(os.path.join(tdir, orig_id + ".json")) is False:
        return None, "原任务 %s 不存在" % orig_id
    query = str(t.get("query") or "").strip()
    if not query:
        return None, "query 不能为空"
    try:
        timeout = int(t.get("timeout") or 180)
    except (TypeError, ValueError):
        timeout = 180
    timeout = max(10, min(timeout, 3600))
    level = t.get("level") if t.get("level") in _TT_LEVELS else "light"
    ttype = t.get("type") if t.get("type") in _tt_types() else _tt_types()[0]
    name = str(t.get("name") or "").strip() or tid
    tags = [str(x).strip() for x in (t.get("tags") or []) if str(x).strip()]
    behavior = [str(x).strip() for x in (t.get("behavior") or t.get("expected", {}).get("behavior") or [])
                if str(x).strip()] if isinstance(t.get("behavior") or t.get("expected"), (list, dict)) else []
    raw_judges = (t.get("judge") if isinstance(t.get("judge"), list)
                  else (t.get("expected") or {}).get("judge") if isinstance(t.get("expected"), dict) else [])
    judges, errs = [], []
    for i, j in enumerate(raw_judges or []):
        if not isinstance(j, dict):
            continue
        kind = j.get("kind")
        if kind not in _TT_KINDS:
            errs.append("判据%d kind 非法: %s" % (i + 1, kind))
            continue
        cj = {"kind": kind}
        if kind == "sandbox_python":
            code = str(j.get("code") or "").strip()
            if not code:
                errs.append("判据%d sandbox_python 缺 code" % (i + 1))
                continue
            cj["code"] = code
            cj["expect"] = str(j.get("expect") or "OK")
            try:
                cj["timeout"] = max(5, min(int(j.get("timeout") or 60), 300))
            except (TypeError, ValueError):
                cj["timeout"] = 60
        elif kind == "tool_not_used":
            pass  # 无需 value
        elif kind == "skill_hit" and (j.get("value") in (True, "true", "True", "")):
            cj["value"] = True
        else:
            v = j.get("value")
            if kind in ("answer_contains_all",):
                vals = [str(x).strip() for x in (v if isinstance(v, list) else str(v or "").split("，")) if str(x).strip()]
                vals = [x for xx in vals for x in xx.split(",") if x.strip()]
                if not vals:
                    errs.append("判据%d %s 需至少一个子串" % (i + 1, kind))
                    continue
                cj["value"] = vals
            elif kind in ("tool_used", "tool_used_any"):
                # tool_used=AND（全部都要用到）；tool_used_any=OR（任一命中即过）
                vals = [x.strip() for x in (v if isinstance(v, list) else str(v or "").split(",")) if x.strip()]
                if not vals:
                    errs.append("判据%d %s 需至少一个工具名" % (i + 1, kind))
                    continue
                cj["value"] = vals[0] if len(vals) == 1 else vals
            elif kind == "sandbox_file_contains":
                path = str(v or j.get("value") or "").strip()
                anys = [x.strip() for x in (j.get("any") if isinstance(j.get("any"), list) else str(j.get("any") or "").split(",")) if x.strip()]
                if not path or not anys:
                    errs.append("判据%d sandbox_file_contains 需路径与任一包含串" % (i + 1))
                    continue
                cj["value"], cj["any"] = path, anys
            elif kind == "answer_structure":
                # 4.2c-2 修：此前落到 else 分支，check/levels/rows/pattern 全丢，
                # 带结构判据的题（IF-09 heading、WR-11 count）在题库里编辑保存会失败。
                chk = str(j.get("check") or "count").strip()
                if chk not in ("count", "wordcount", "heading", "table", "seq"):
                    errs.append("判据%d answer_structure check 非法: %s" % (i + 1, chk))
                    continue
                cj["check"] = chk
                if chk == "count":
                    if j.get("pattern"):
                        cj["pattern"] = str(j["pattern"])
                    if j.get("value") not in (None, ""):
                        try:
                            cj["value"] = int(float(j["value"]))
                        except (TypeError, ValueError):
                            errs.append("判据%d answer_structure count 的 value 需整数" % (i + 1))
                            continue
                    elif j.get("min") not in (None, ""):
                        try:
                            cj["min"] = max(0, int(float(j["min"])))
                        except (TypeError, ValueError):
                            errs.append("判据%d answer_structure count 的 min 需整数" % (i + 1))
                            continue
                    else:
                        errs.append("判据%d answer_structure count 需 value 或 min" % (i + 1))
                        continue
                elif chk == "wordcount":
                    for _k in ("min", "max"):
                        if j.get(_k) not in (None, ""):
                            try:
                                cj[_k] = max(0, int(float(j[_k])))
                            except (TypeError, ValueError):
                                pass
                    if "min" not in cj and "max" not in cj:
                        errs.append("判据%d answer_structure wordcount 需 min 或 max" % (i + 1))
                        continue
                elif chk == "heading":
                    lv = []
                    for x in (j.get("levels") or [1, 2, 3]):
                        try:
                            lv.append(int(float(x)))
                        except (TypeError, ValueError):
                            continue
                    cj["levels"] = lv or [1, 2, 3]
                    try:
                        cj["min_each"] = max(1, int(float(j.get("min_each") or 1)))
                    except (TypeError, ValueError):
                        cj["min_each"] = 1
                elif chk == "table":
                    for _k in ("rows", "cols"):
                        if j.get(_k) not in (None, ""):
                            try:
                                cj[_k] = max(1, int(float(j[_k])))
                            except (TypeError, ValueError):
                                pass
                    if "rows" not in cj and "cols" not in cj:
                        cj["rows"] = 1
                elif chk == "seq":
                    try:
                        cj["count"] = max(1, int(float(j.get("count") or 1)))
                    except (TypeError, ValueError):
                        cj["count"] = 1
                    if j.get("prefix"):
                        cj["prefix"] = str(j["prefix"])
            elif kind == "answer_number":
                # v4.3-C1 修：此前落到 else 分支被 str() 成 "[20, 200]" 字符串，
                # 判分端 float() 全失败→判据静默失效（空判必然通过）。这里规整成数字列表。
                vals = v if isinstance(v, list) else [v]
                nums = []
                for x in vals:
                    try:
                        nums.append(float(str(x).replace(",", "").strip()))
                    except (TypeError, ValueError):
                        continue
                if not nums:
                    errs.append("判据%d answer_number 需至少一个数字" % (i + 1))
                    continue
                cj["value"] = nums
                if j.get("tolerance") not in (None, ""):
                    try:
                        cj["tolerance"] = abs(float(j.get("tolerance")))
                    except (TypeError, ValueError):
                        pass
            elif kind == "latency_max":
                try:
                    cj["value"] = max(1, min(int(float(v)), 3600))
                except (TypeError, ValueError):
                    errs.append("判据%d latency_max 需数字秒" % (i + 1))
                    continue
            else:
                sv = str(v or "").strip()
                if not sv:
                    errs.append("判据%d %s 缺 value" % (i + 1, kind))
                    continue
                cj["value"] = sv
        judges.append(cj)
    if errs:
        return None, "；".join(errs[:4])
    if not judges:
        return None, "至少需要一条判分判据"
    clean = {"id": tid, "name": name, "level": level, "type": ttype,
             "tags": tags, "query": query, "timeout": timeout,
             "expected": {"behavior": behavior, "judge": judges}}
    # v4.3-C1：setup 夹具代码（跑题前在沙箱 /workspace 执行）此前被规整器丢弃，
    # 导致在题目库编辑任何带夹具的题都会静默清空 setup —— 这里透传并做语法校验。
    setup = t.get("setup") if isinstance(t.get("setup"), dict) else {}
    code = str(setup.get("code") or "").strip()
    if code:
        try:
            compile(code, "<setup>", "exec")
        except SyntaxError as e:
            return None, "setup 代码语法错误: %s（第 %s 行）" % (e.msg, e.lineno)
        try:
            stimeout = max(5, min(int(setup.get("timeout") or 60), 600))
        except (TypeError, ValueError):
            stimeout = 60
        clean["setup"] = {"code": code, "timeout": stimeout}
    if t.get("ai_draft"):
        clean["ai_draft"] = True
        if isinstance(t.get("ai_meta"), dict):
            clean["ai_meta"] = t["ai_meta"]
    return clean, None


def _tt_write(clean, orig_id=None):
    tdir = os.path.join(TASKRUN_DIR, "tasks")
    if orig_id and orig_id != clean["id"]:
        old = os.path.join(tdir, orig_id + ".json")
        if os.path.isfile(old):
            os.remove(old)
    fp = os.path.join(tdir, clean["id"] + ".json")
    with open(fp, "w", encoding="utf-8") as f:
        json.dump(clean, f, ensure_ascii=False, indent=2)
    return fp


def _ts_write(name, desc, tasks):
    if not re.match(r"^[a-z][a-z0-9_]{1,23}$", name or ""):
        return "套件名需小写字母开头的 2~24 位小写/数字/下划线"
    sdir = os.path.join(TASKRUN_DIR, "suites")
    fp = os.path.join(sdir, name + ".json")
    with open(fp, "w", encoding="utf-8") as f:
        json.dump({"name": name, "desc": desc, "tasks": sorted(set(tasks))},
                  f, ensure_ascii=False, indent=2)
    return None


def _api_testtasks(body):
    """任务 CRUD 总入口：action = create | update | delete。"""
    act = str(body.get("action") or "").strip()
    if act == "delete":
        tid = str(body.get("id") or "").strip()
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,39}$", tid):
            return 400, {"ok": False, "error": "非法任务ID"}
        fp = os.path.join(TASKRUN_DIR, "tasks", tid + ".json")
        if not os.path.isfile(fp):
            return 404, {"ok": False, "error": "任务不存在"}
        os.remove(fp)
        try:
            _dryruns.delete_all(tid)      # 4.2c-2：题目没了，试跑档案一并清
        except Exception:
            pass
        removed_from = []
        sdir = os.path.join(TASKRUN_DIR, "suites")
        for fn in os.listdir(sdir):
            if not fn.endswith(".json"):
                continue
            sp = os.path.join(sdir, fn)
            try:
                with open(sp, encoding="utf-8") as f:
                    s = json.load(f)
            except Exception:
                continue
            if tid in (s.get("tasks") or []):
                s["tasks"] = [x for x in s["tasks"] if x != tid]
                with open(sp, "w", encoding="utf-8") as f:
                    json.dump(s, f, ensure_ascii=False, indent=2)
                removed_from.append(s.get("name") or fn[:-5])
        return 200, {"ok": True, "removed_from": removed_from}
    task = body.get("task")
    if act == "update":
        orig = str(body.get("orig_id") or "").strip()
        if not orig:
            return 400, {"ok": False, "error": "update 需要 orig_id"}
    else:
        act = "create"
        orig = None
    # 表单/外部客户端未提交 setup 时，沿用磁盘上的夹具代码与草稿标记（防静默丢失）
    if isinstance(task, dict):
        try:
            with open(os.path.join(TASKRUN_DIR, "tasks", orig + ".json"),
                      encoding="utf-8") as f:
                old_task = json.load(f)
        except Exception:
            old_task = {}
        if not task.get("setup") and old_task.get("setup"):
            task["setup"] = old_task["setup"]
        if old_task.get("ai_draft") and not task.get("ai_draft"):
            task["ai_draft"] = True
            task["ai_meta"] = old_task.get("ai_meta")
    clean, err = _tt_normalize(task, orig_id=orig)
    if err:
        return 400, {"ok": False, "error": err}
    _tt_write(clean, orig_id=orig)
    return 200, {"ok": True, "id": clean["id"]}


# ---------------- AI 出题（v4.3-C1：测试集管理 · 与题目库并列） ----------------
_AIGEN_TRIALS = os.path.join(TASKRUN_DIR, "aigen_trials.json")


def _aigen_trials():
    try:
        with open(_AIGEN_TRIALS, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _aigen_record_trial(tid, rec):
    """单题试跑结果回写到试跑索引（AI 出题页展示"最近试跑"）。"""
    if not tid:
        return
    m = _aigen_trials()
    m[tid] = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
              "passed": bool(rec.get("passed")), "wall": rec.get("wall"),
              "error": (rec.get("error") or "")[:160]}
    try:
        os.makedirs(os.path.dirname(_AIGEN_TRIALS), exist_ok=True)
        with open(_AIGEN_TRIALS, "w", encoding="utf-8") as f:
            json.dump(m, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def _rec_brief(tid):
    """草稿卡片上的录制标记（只读 manifest 摘要，不触发任何采集）。"""
    try:
        m = _rec.manifest(tid) or {}
    except Exception:
        return None
    if not m:
        return None
    rp = m.get("replay") or {}
    snap = m.get("snapshot") or {}
    return {"verdict": m.get("verdict"), "miss": rp.get("miss"),
            "hits": rp.get("hits"), "at": m.get("recorded_at"),
            "digest": snap.get("digest")}


def _aigen_get():
    tasks, _, _ = _tt_scan()
    tm = _aigen_trials()
    drafts = []
    for t in tasks:
        if not t.get("ai_draft"):
            continue
        drafts.append({
            "id": t.get("id"), "name": t.get("name"), "level": t.get("level"),
            "type": t.get("type"), "ai_draft": True,
            "ai_meta": t.get("ai_meta") or {},
            "n_judge": len(((t.get("expected") or {}).get("judge")) or []),
            "trial": tm.get(t.get("id")),
            "recording": _rec_brief(t.get("id")),
        })
    drafts.sort(key=lambda x: str((x.get("ai_meta") or {}).get("created_at") or ""),
                reverse=True)
    return {"ok": True, "state": aigen.state(), "drafts": drafts,
            "types": _tt_types(), "kinds": list(aigen.KINDS_ALLOWED),
            "model": aigen.AIGEN_MODEL}


def _aigen_post(body):
    """action = generate | adopt | delete。"""
    act = str(body.get("action") or "").strip()
    tid = str(body.get("id") or "").strip()
    tdir = os.path.join(TASKRUN_DIR, "tasks")
    if act == "generate":
        def _validate(t):
            return _tt_normalize(t)

        def _save(clean, meta):
            fp = os.path.join(tdir, clean["id"] + ".json")
            clean["ai_draft"] = True
            clean["ai_meta"] = meta
            with open(fp, "w", encoding="utf-8") as f:
                json.dump(clean, f, ensure_ascii=False, indent=2)
            return fp

        tasks, _, _ = _tt_scan()
        try:
            n = max(1, min(5, int(body.get("n") or 1)))
        except (TypeError, ValueError):
            n = 1
        ttype = str(body.get("type") or "").strip() or _tt_types()[0]
        if ttype not in _tt_types():
            return 400, {"ok": False, "error": "未知任务类型: %s" % ttype}
        ok, res = aigen.start_async(
            n, str(body.get("domain") or "").strip(),
            str(body.get("level") or "medium"), ttype, _tt_types(),
            [t.get("id") for t in tasks], [t.get("name") for t in tasks],
            _validate, _save)
        return 200, {"ok": ok, "error": None if ok else str(res),
                     "result": res if ok else None}
    if act in ("adopt", "delete"):
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,39}$", tid):
            return 400, {"ok": False, "error": "非法任务ID"}
        fp = os.path.join(tdir, tid + ".json")
        if not os.path.isfile(fp):
            return 404, {"ok": False, "error": "草稿不存在: %s" % tid}
        if act == "delete":
            os.remove(fp)
            try:
                _dryruns.delete_all(tid)
            except Exception:
                pass
            return 200, {"ok": True, "deleted": tid}
        try:
            with open(fp, encoding="utf-8") as f:
                t = json.load(f)
        except Exception as e:
            return 500, {"ok": False, "error": "读取失败: %s" % str(e)[:120]}
        t.pop("ai_draft", None)
        t.pop("ai_meta", None)
        with open(fp, "w", encoding="utf-8") as f:
            json.dump(t, f, ensure_ascii=False, indent=2)
        return 200, {"ok": True, "adopted": tid}
    return 400, {"ok": False, "error": "非法 action: %s" % act}


def _api_testsuites(body):
    """套件 CRUD 总入口（v0.9 批次1）：action = save(默认,成员+描述) | create | rename | delete。"""
    sdir = os.path.join(TASKRUN_DIR, "suites")
    act = str(body.get("action") or "save").strip() or "save"
    name = str(body.get("name") or "").strip()

    def sp(n):
        return os.path.join(sdir, n + ".json")

    if act == "save":
        err = _ts_write(name, str(body.get("desc") or "").strip(),
                        [str(x) for x in (body.get("tasks") or [])])
        return (400, {"ok": False, "error": err}) if err else (200, {"ok": True})
    if act == "create":
        if not re.match(r"^[a-z][a-z0-9_]{1,23}$", name):
            return 400, {"ok": False, "error": "套件名需小写字母开头的 2~24 位小写/数字/下划线"}
        if os.path.isfile(sp(name)):
            return 400, {"ok": False, "error": "套件 %s 已存在" % name}
        err = _ts_write(name, str(body.get("desc") or "").strip(),
                        [str(x) for x in (body.get("tasks") or [])])
        return (400, {"ok": False, "error": err}) if err else (200, {"ok": True})
    if act == "rename":
        nn = str(body.get("new_name") or "").strip()
        if not re.match(r"^[a-z][a-z0-9_]{1,23}$", nn):
            return 400, {"ok": False, "error": "新套件名需小写字母开头的 2~24 位小写/数字/下划线"}
        if not re.match(r"^[a-z][a-z0-9_]{1,23}$", name) or not os.path.isfile(sp(name)):
            return 404, {"ok": False, "error": "原套件 %s 不存在" % name}
        if nn == name:
            return 200, {"ok": True}
        if os.path.isfile(sp(nn)):
            return 400, {"ok": False, "error": "套件 %s 已存在" % nn}
        with open(sp(name), encoding="utf-8") as f:
            s = json.load(f)
        s["name"] = nn
        with open(sp(nn), "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=2)
        os.remove(sp(name))
        return 200, {"ok": True}
    if act == "delete":
        if not re.match(r"^[a-z][a-z0-9_]{1,23}$", name) or not os.path.isfile(sp(name)):
            return 404, {"ok": False, "error": "套件 %s 不存在" % name}
        os.remove(sp(name))
        return 200, {"ok": True}
    return 400, {"ok": False, "error": "非法 action: %s" % act}


def _api_testtypes(body):
    """任务类型受控扩展（v0.9 批次1）：action = create | delete。有任务引用的类型禁删。"""
    act = str(body.get("action") or "").strip()
    name = str(body.get("name") or "").strip()
    if not re.match(r"^[a-z][a-z0-9_]{1,19}$", name):
        return 400, {"ok": False, "error": "类型名需小写字母开头的 2~20 位小写/数字/下划线"}
    cur = _tt_types()
    if act == "create":
        if name in cur:
            return 400, {"ok": False, "error": "类型 %s 已存在" % name}
        cur.append(name)
    elif act == "delete":
        if name not in cur:
            return 404, {"ok": False, "error": "类型 %s 不存在" % name}
        if len(cur) <= 1:
            return 400, {"ok": False, "error": "至少保留一个类型"}
        tasks, _, _ = _tt_scan()
        refs = [t.get("id") for t in tasks if t.get("type") == name]
        if refs:
            return 400, {"ok": False,
                         "error": "类型 %s 有 %d 道任务引用（%s%s），不可删除"
                                  % (name, len(refs), "、".join(refs[:4]), "…" if len(refs) > 4 else "")}
        cur = [x for x in cur if x != name]
    else:
        return 400, {"ok": False, "error": "非法 action: %s" % act}
    with open(_TT_TYPES_FILE, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=2)
    return 200, {"ok": True, "types": cur}


# ---------------- 批次2：导入导出 JSON+CSV 双轨（预览确认制） ----------------
def _judge_to_dsl(j):
    """判据 dict → 单行 DSL 字符串。CSV 单元格内一行一条判据：
    kind:value；sandbox_python 的参数为单行 JSON（代码换行经 \\n 转义，Excel 安全）。"""
    k = j.get("kind", "")
    if k == "tool_not_used":
        return k
    if k == "sandbox_python":
        return k + ":" + json.dumps(
            {"code": j.get("code", ""), "expect": j.get("expect", "OK"),
             "timeout": j.get("timeout", 60)}, ensure_ascii=False, separators=(",", ":"))
    if k == "sandbox_file_contains":
        return k + ":" + "|".join([str(j.get("value", ""))] + [str(x) for x in (j.get("any") or [])])
    v = j.get("value")
    if isinstance(v, list):
        v = ",".join(str(x) for x in v)
    return k + ":" + ("" if v is True else str(v if v is not None else ""))


def _dsl_to_judge(line):
    """单行 DSL → 判据 dict。返回 (judge, err)。"""
    line = line.strip()
    if not line:
        return None, "空判据行"
    k, _, val = line.partition(":")
    k = k.strip()
    if k not in _TT_KINDS:
        return None, "未知判据类型: %s" % k[:40]
    j = {"kind": k}
    if k == "tool_not_used":
        return j, None
    if k == "sandbox_python":
        try:
            d = json.loads(val)
        except Exception:
            return None, "sandbox_python 参数需为单行 JSON（导出格式）"
        if not isinstance(d, dict):
            return None, "sandbox_python 参数需为 JSON 对象"
        j.update({"code": str(d.get("code") or ""), "expect": str(d.get("expect") or "OK"),
                  "timeout": d.get("timeout") or 60})
        return j, None
    if k == "sandbox_file_contains":
        parts = [x.strip() for x in val.split("|")]
        j["value"] = parts[0]
        j["any"] = [x for x in parts[1:] if x]
        return j, None
    if val.strip() == "":
        if k == "skill_hit":
            j["value"] = True
            return j, None
        return None, "判据 %s 缺 value" % k
    j["value"] = val.strip()
    return j, None


def _parse_json_tasks(text):
    """JSON 导出格式 → [(task_dict, []), ...] + suites。兼容裸数组与 {tasks,suites} 对象。"""
    if text.startswith("\ufeff"):
        text = text[1:]
    d = json.loads(text)
    if isinstance(d, list):
        d = {"tasks": d}
    if not isinstance(d, dict) or not isinstance(d.get("tasks"), list):
        raise ValueError("JSON 需为任务数组或含 tasks 数组的对象")
    items = [(t, []) for t in d["tasks"] if isinstance(t, dict)]
    suites = [s for s in (d.get("suites") or [])
              if isinstance(s, dict) and str(s.get("name") or "").strip()]
    return items, suites


def _parse_csv_tasks(text):
    """CSV → [(task_dict, parse_errs), ...]。列：id,name,level,type,tags,timeout,query,behavior,judge,suites。
    兼容 Excel 导出的 UTF-8 BOM 头（否则 DictReader 字段名带 \\ufeff 导致整行失效）。"""
    if text.startswith("\ufeff"):
        text = text[1:]
    rdr = csv.DictReader(io.StringIO(text))
    items = []
    for row in rdr:
        row = {(k or "").strip().lower(): (v if v is not None else "")
               for k, v in row.items() if k}
        judges, errs = [], []
        for ln in (row.get("judge") or "").splitlines():
            if not ln.strip():
                continue
            j, e = _dsl_to_judge(ln)
            if e:
                errs.append(e)
            else:
                judges.append(j)
        if errs:
            errs.append("判据 DSL 有误，该行不会入库")
        t = {"id": (row.get("id") or "").strip(), "name": (row.get("name") or "").strip(),
             "level": (row.get("level") or "light").strip(),
             "type": (row.get("type") or "").strip(),
             "tags": [x.strip() for x in (row.get("tags") or "").split(",") if x.strip()],
             "timeout": (row.get("timeout") or "180").strip(),
             "query": (row.get("query") or "").strip(),
             "behavior": [x.strip() for x in (row.get("behavior") or "").splitlines() if x.strip()],
             "judge": judges}
        items.append((t, errs))
    return items


_CSV_FIELDS = ["id", "name", "level", "type", "tags", "timeout", "query", "behavior", "judge", "suites"]


def _export_csv(tasks, refs):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(_CSV_FIELDS)
    for t in tasks:
        exp = (t.get("expected") or {})
        judges = exp.get("judge") or t.get("judge") or []
        behavior = exp.get("behavior") or t.get("behavior") or []
        w.writerow([t.get("id"), t.get("name"), t.get("level"), t.get("type"),
                    ",".join(t.get("tags") or []), t.get("timeout"),
                    t.get("query"), "\n".join(behavior),
                    "\n".join(_judge_to_dsl(j) for j in judges),
                    ",".join(sorted(refs.get(t.get("id") or "", [])))])
    return buf.getvalue()


_EXPORT_CSV_TEMPLATE = (
    "id,name,level,type,tags,timeout,query,behavior,judge,suites\r\n"
    "LT-TOOL-02,示例：沙箱四则运算,light,tool,,180,"
    "\"请用 run_python 计算 (123+456)*2 并把结果写入 /workspace/result.txt\","
    "\"调用 run_python\n结果文件包含 1158\","
    "\"tool_used:run_python\nsandbox_file_contains:/workspace/result.txt|1158\nlatency_max:120\","
    "smoke\r\n")


def _api_testio_preview(body):
    """导入预览：解析 JSON/CSV，逐条校验，标红冲突与错误；不写盘。"""
    content = str(body.get("content") or "")
    if len(content) > 4 * 1024 * 1024:
        return 400, {"ok": False, "error": "内容超过 4MB 上限"}
    fmt = str(body.get("format") or "").strip().lower()
    if not fmt:
        fmt = "json" if content.lstrip().startswith(("{", "[")) else "csv"
    if fmt not in ("json", "csv"):
        return 400, {"ok": False, "error": "非法 format: %s（仅支持 json/csv）" % fmt}
    suites_in = []
    try:
        if fmt == "json":
            items, suites_in = _parse_json_tasks(content)
        else:
            items = _parse_csv_tasks(content)
    except Exception as e:
        return 400, {"ok": False, "error": "解析失败: %s" % str(e)[:200]}
    if not items and not suites_in:
        return 400, {"ok": False, "error": "未解析到任何任务"}
    tasks_cur, _, suites_cur = _tt_scan()
    ids_cur = {t.get("id") for t in tasks_cur}
    names_cur = {s["name"] for s in suites_cur}
    rows = []
    for t, perrs in items:
        tid = str(t.get("id") or "").strip() if isinstance(t, dict) else ""
        exp = (t.get("expected") or {}) if isinstance(t, dict) else {}
        n_j = len(exp.get("judge") or t.get("judge") or [])
        row = {"id": tid, "name": str(t.get("name") or "") if isinstance(t, dict) else "",
               "level": str(t.get("level") or "") if isinstance(t, dict) else "",
               "type": str(t.get("type") or "") if isinstance(t, dict) else "",
               "query": (str(t.get("query") or "") if isinstance(t, dict) else "")[:60],
               "n_judge": n_j}
        if perrs:
            row.update({"status": "error", "error": "；".join(perrs[:3])})
        else:
            exists = tid in ids_cur
            clean, err = _tt_normalize(t, orig_id=(tid if exists else None))
            if err:
                row.update({"status": "error", "error": err})
            else:
                row.update({"status": "update" if exists else "new", "error": ""})
        rows.append(row)
    srows = [{"name": str(s.get("name")), "n_tasks": len(s.get("tasks") or []),
              "status": "merge" if str(s.get("name")) in names_cur else "new"}
             for s in suites_in]
    return 200, {"ok": True, "format": fmt, "rows": rows, "suites": srows,
                 "n_new": sum(1 for r in rows if r["status"] == "new"),
                 "n_update": sum(1 for r in rows if r["status"] == "update"),
                 "n_error": sum(1 for r in rows if r["status"] == "error")}


def _api_testio_commit(body):
    """导入提交：服务端按同一解析口径重解析（不信任客户端回传状态），只写校验通过的条目。"""
    content = str(body.get("content") or "")
    if len(content) > 4 * 1024 * 1024:
        return 400, {"ok": False, "error": "内容超过 4MB 上限"}
    fmt = str(body.get("format") or "").strip().lower()
    try:
        suites_in = []
        if fmt == "json":
            items, suites_in = _parse_json_tasks(content)
        elif fmt == "csv":
            items = _parse_csv_tasks(content)
        else:
            return 400, {"ok": False, "error": "非法 format: %s" % fmt}
    except Exception as e:
        return 400, {"ok": False, "error": "解析失败: %s" % str(e)[:200]}
    ids_cur = {t.get("id") for t in _tt_scan()[0]}
    written, skipped = [], []
    for t, perrs in items:
        tid = str(t.get("id") or "").strip() if isinstance(t, dict) else ""
        if perrs or not tid:
            skipped.append({"id": tid or "-", "reason": "解析/校验失败"})
            continue
        exists = tid in ids_cur
        clean, err = _tt_normalize(t, orig_id=(tid if exists else None))
        if err:
            skipped.append({"id": tid, "reason": err[:120]})
            continue
        _tt_write(clean, orig_id=(tid if exists else None))
        ids_cur.add(tid)
        written.append(tid)
    s_merged = 0
    for s in suites_in:
        name = str(s.get("name") or "").strip()
        if not re.match(r"^[a-z][a-z0-9_]{1,23}$", name):
            continue
        sdir = os.path.join(TASKRUN_DIR, "suites")
        fp = os.path.join(sdir, name + ".json")
        old_tasks = []
        if os.path.isfile(fp):
            try:
                with open(fp, encoding="utf-8") as f:
                    old_tasks = json.load(f).get("tasks") or []
            except Exception:
                pass
        merged = sorted(set(old_tasks) | {str(x) for x in (s.get("tasks") or [])})
        if _ts_write(name, str(s.get("desc") or ""), merged) is None:
            s_merged += 1
    return 200, {"ok": True, "written": written, "skipped": skipped, "suites_merged": s_merged}


# ---------------- 批次3：单题试跑（页内 dryrun + 判分明细回显） ----------------
# ---------------- 批次4：判据起草 + 三连跑稳定性（4.2c-2） ----------------
_ST = {"status": "idle"}          # idle|running|done|error；done 时含 result
_ST_LOCK = threading.Lock()


def _c2_task(tid):
    """按 id 取题目（与题目库同源，含 ai_draft 字段）。"""
    tasks, _, _ = _tt_scan()
    for t in tasks:
        if t.get("id") == tid:
            return t
    return None


def _api_criteria_get(tid):
    """基于该题的试跑档案起草判据（纯规则，只出草稿）。"""
    tid = str(tid or "").strip()
    t = _c2_task(tid)
    if not t:
        return 404, {"ok": False, "error": "题目不存在: %s" % tid}
    runs = _dryruns.list_runs(tid)
    if not runs:
        return 200, {"ok": True, "id": tid, "items": [], "runs": _dryruns.summarize(tid),
                     "msg": "该题还没有试跑记录，先点「试跑」再起草判据"}
    items = _crit.draft(t, runs)
    return 200, {"ok": True, "id": tid, "items": items,
                 "runs": _dryruns.summarize(tid),
                 "n_trace": sum(1 for r in runs if r.get("trace")),
                 "msg": "" if items else "本次试跑没有提取到可起草的判据"}


def _api_criteria_apply(body):
    """把用户勾选（可编辑）的判据并入题目。人拍板后才落库。"""
    tid = str(body.get("id") or "").strip()
    t = _c2_task(tid)
    if not t:
        return 404, {"ok": False, "error": "题目不存在: %s" % tid}
    items = body.get("items") or []
    if not isinstance(items, list) or not items:
        return 400, {"ok": False, "error": "没有勾选任何判据"}
    fixed = []
    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            fixed.append(_crit.parse_text(it, it.get("text")))
        except Exception as e:
            return 400, {"ok": False, "error": "判据参数无法解析: %s" % str(e)[:120]}
    existing = (t.get("expected") or {}).get("judge") or []
    merged, added = _crit.merge_judges(existing, fixed)
    if not added:
        return 200, {"ok": True, "added": 0, "total": len(merged),
                     "msg": "勾选的判据已全部存在，无需重复添加"}
    # 走题目库同一套规整与落盘（校验、备份、引用检查全复用）
    t2 = dict(t)
    t2["expected"] = dict(t.get("expected") or {})
    t2["expected"]["judge"] = merged
    rc, resp = _api_testtasks({"action": "update", "orig_id": tid, "task": t2})
    if rc != 200:
        return rc, resp
    return 200, {"ok": True, "added": added, "total": len(merged),
                 "msg": "已并入 %d 条判据，共 %d 条" % (added, len(merged))}


def _st_runner(tid, times):
    """后台跑 N 次同一道题，逐次落档案，结束后做稳定性比对。"""
    try:
        t = _c2_task(tid)
        if not t:
            with _ST_LOCK:
                _ST.update(status="error", error="题目不存在: %s" % tid)
            return
        for i in range(times):
            if _ST.get("cancel"):
                break
            with _ST_LOCK:
                _ST.update(step="第 %d/%d 次试跑…" % (i + 1, times), done=i)
            task = dict(t)
            task["user_id"] = "dryrun-%s-%d" % (tid, int(time.time()))
            try:
                rec = taskrun.run_one(task, verbose=False, keep_trace=True) or {}
            except Exception as e:
                rec = {"id": tid, "passed": False, "error": str(e)[:200]}
            try:
                _dryruns.save(tid, rec)
            except Exception:
                pass
        runs = _dryruns.list_runs(tid, times)
        res = _stab.compare(_c2_task(tid) or t, runs)
        with _ST_LOCK:
            _ST.update(status="done", step="完成", result=res,
                       peakable=_stab.gateable(res))
    except Exception as e:
        with _ST_LOCK:
            _ST.update(status="error", error=str(e)[:240])


def _api_stability_start(body):
    tid = str(body.get("id") or "").strip()
    if not _c2_task(tid):
        return 404, {"ok": False, "error": "题目不存在: %s" % tid}
    try:
        times = max(2, min(int(body.get("times") or 3), 5))
    except (TypeError, ValueError):
        times = 3
    with _DR_LOCK:
        if _DR.get("status") == "running":
            return 409, {"ok": False, "error": "单题试跑进行中，请稍后"}
    with _ST_LOCK:
        if _ST.get("status") == "running":
            return 409, {"ok": False, "error": "稳定性检测已在运行中"}
        _ST.clear()
        _ST.update(status="running", id=tid, times=times, done=0,
                   started=time.strftime("%Y-%m-%d %H:%M:%S"), step="准备中…")
    threading.Thread(target=_st_runner, args=(tid, times), daemon=True).start()
    return 200, {"ok": True, "id": tid, "times": times}


def _api_stability_state():
    with _ST_LOCK:
        return 200, dict(_ST)


def _api_stability_cancel():
    with _ST_LOCK:
        if _ST.get("status") != "running":
            return 200, {"ok": True, "msg": "当前没有运行中的检测"}
        _ST["cancel"] = True
        _ST["step"] = "正在取消…"
    return 200, {"ok": True}


def _api_dryruns_get(tid):
    """试跑档案列表（判据面板与排查用）。"""
    tid = str(tid or "").strip()
    runs = _dryruns.list_runs(tid)
    out = [{"ts": r.get("ts"), "passed": r.get("passed"), "wall": r.get("wall"),
            "turns": r.get("turns"), "error": r.get("error"),
            "n_tools": len(r.get("tools") or []),
            "has_trace": bool(r.get("trace"))} for r in runs]
    return 200, {"ok": True, "id": tid, "n": len(out), "runs": out}


def _dr_runner(task):
    """后台试跑线程：整段复用 taskrun.run_one（setup 夹具/提交编排器/逐条判据/计时全同口径）。
    user_id 已隔离为 dryrun-<id>-<ts>，不污染跑测历史会话。"""
    try:
        # 4.2c-2：试跑同时留档（答案全文 + 精简工具轨迹），供判据起草与稳定性比对
        rec = taskrun.run_one(task, verbose=False, keep_trace=True) or {}
        _aigen_record_trial(task.get("id"), rec)
        try:
            _dryruns.save(task.get("id"), rec)
        except Exception:
            pass
        with _DR_LOCK:
            _DR.update({"status": "done", "passed": bool(rec.get("passed")),
                        "wall": rec.get("wall"), "judges": rec.get("judges") or [],
                        "answer_head": rec.get("answer_head") or "",
                        "tools": rec.get("tools") or [], "skills": rec.get("skills") or [],
                        "llm_sec": rec.get("llm_sec"), "tool_sec": rec.get("tool_sec"),
                        "turns": rec.get("turns"), "error": rec.get("error")})
    except Exception as e:
        with _DR_LOCK:
            _DR.update({"status": "error", "error": str(e)[:200]})


def _api_testsets_dryrun(body):
    """发起单题试跑。互斥：套件跑测进行中→拒绝；试跑进行中→拒绝（单槽）。"""
    tid = str(body.get("id") or "").strip()
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,39}$", tid):
        return 404, {"ok": False, "error": "非法任务ID"}
    fp = os.path.join(TASKRUN_DIR, "tasks", tid + ".json")
    if not os.path.isfile(fp):
        return 404, {"ok": False, "error": "任务 %s 不存在（试跑针对已保存版本）" % tid}
    if _tc_public_state()["running"]:
        return 409, {"ok": False, "error": "套件跑测进行中，暂不能试跑；请等跑测结束后再试"}
    if _rec.busy():
        return 409, {"ok": False,
                     "error": "一键录制进行中（%s），通道正在录制/回放，暂不能试跑" % (_rec.state().get("id") or "")}
    with _DR_LOCK:
        if _DR.get("status") == "running":
            return 409, {"ok": False, "error": "已有单题试跑进行中（%s）" % _DR.get("id")}
        with open(fp, encoding="utf-8") as f:
            task = json.load(f)
        task["user_id"] = "dryrun-%s-%d" % (tid.lower(), int(time.time()))
        _DR.clear()
        _DR.update({"status": "running", "id": tid, "name": task.get("name"),
                    "level": task.get("level"), "user_id": task["user_id"],
                    "timeout": task.get("timeout") or 300, "started": time.time()})
    threading.Thread(target=_dr_runner, args=(task,), daemon=True).start()
    return 200, {"ok": True, "user_id": _DR.get("user_id")}


# ---------------- 批次5：入库 + 一键录制（4.2c-3） ----------------

def _api_record_start(body):
    """发起一键录制。互斥：套件跑测 / 单题试跑 / 另一条录制都不允许并行。"""
    tid = str(body.get("id") or "").strip()
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,39}$", tid):
        return 400, {"ok": False, "error": "非法任务ID"}
    if _tc_public_state()["running"]:
        return 409, {"ok": False, "error": "套件跑测进行中，暂不能录制"}
    if _DR.get("status") == "running":
        return 409, {"ok": False, "error": "单题试跑进行中，暂不能录制"}
    task = _c2_task(tid)
    if not task:
        return 404, {"ok": False, "error": "任务不存在: %s" % tid}
    ok, err = _rec.start(task, {"source": "portal"}, settings_api.pg_query)
    return (200 if ok else 409), {"ok": ok, "error": err, "state": _rec.state()}


def _api_record_state():
    st = _rec.state()
    if st.get("status") == "idle":
        try:
            ms = _rec.load_all()
            if ms:
                latest = max(ms.values(), key=lambda m: str(m.get("recorded_at") or ""))
                rp = latest.get("replay") or {}
                st["last"] = {"id": latest.get("task_id"), "verdict": latest.get("verdict"),
                              "miss": rp.get("miss"), "hits": rp.get("hits"),
                              "at": latest.get("recorded_at")}
        except Exception:
            pass
    return 200, st


def _api_record_cancel():
    _rec.cancel()
    return 200, {"ok": True}


_REG_CACHE = {}
_REG_TTL = 5.0


def _registry_resolve(service, need=None):
    """服务寻址（v4.3）：从 service_registry 取存活实例，带 5s 进程内缓存。

    缓存是为延迟服务的：调用方（编排器挂接 MCP、4.4 的沙箱寻址）命中即纯内存
    返回，未命中才走一次 psycopg2。「解析 < 50ms」的验收就是缓存命中这条路径。
    """
    import time as _t
    ck = (service, tuple(sorted(need or [])))
    hit = _REG_CACHE.get(ck)
    if hit and hit[0] > _t.time():
        return {"ok": True, "service": service, "resolved": hit[1], "cached": True}
    sql = ("SELECT service,node,endpoint,transport,tools,version,"
           "EXTRACT(EPOCH FROM (now()-heartbeat_at))::int AS age_sec,ttl_sec "
           "FROM service_registry WHERE service=%s AND status='up' "
           "ORDER BY heartbeat_at DESC")
    r = settings_api.pg_query(sql, [service])
    if not isinstance(r, dict) or not r.get("ok"):
        return {"ok": False, "service": service,
                "error": (r or {}).get("error") or "PG 查询失败"}
    rows = [x for x in (r.get("rows") or [])
            if int(x.get("age_sec") or 0) <= int(x.get("ttl_sec") or 45)]
    if need:
        rows = [x for x in rows if set(need) <= set(x.get("tools") or [])]
    got = rows[0] if rows else None
    _REG_CACHE[ck] = (_t.time() + _REG_TTL, got)
    return {"ok": True, "service": service, "resolved": got,
            "candidates": len(rows), "cached": False}


def _api_recordings_get():
    """录制档案列表（最新一份/题）+ 自制套件成员。"""
    ms = _rec.load_all()
    suite = _pub.load_suite()
    tasks, _, _ = _tt_scan()
    tmap = {t.get("id"): t for t in tasks}
    out = []
    for tid, m in sorted(ms.items(),
                         key=lambda kv: str((kv[1] or {}).get("recorded_at") or ""),
                         reverse=True):
        m = m or {}
        rp = m.get("replay") or {}
        fx = m.get("fixtures") or {}
        snap = m.get("snapshot") or {}
        out.append({"id": tid,
                    "name": (tmap.get(tid) or {}).get("name") or m.get("task_name"),
                    "verdict": m.get("verdict"),
                    "reason": m.get("verdict_reason"),
                    "miss": rp.get("miss"),
                    "hits": rp.get("hits"),
                    "attempts": m.get("attempts"),
                    "recorded_at": m.get("recorded_at"),
                    "records": fx.get("records"),
                    "files": fx.get("files") or [],
                    "snapshot_digest": snap.get("digest"),
                    "label": m.get("label"),
                    "in_suite": tid in (suite.get("tasks") or []),
                    "is_draft": bool((tmap.get(tid) or {}).get("ai_draft"))})
    return 200, {"ok": True, "recordings": out, "suite": suite,
                 "busy": _rec.busy(), "current": _rec.state()}


def _api_publish_post(body):
    """action = publish（默认）| unpublish。"""
    act = str(body.get("action") or "publish").strip() or "publish"
    tid = str(body.get("id") or "").strip()
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,39}$", tid):
        return 400, {"ok": False, "error": "非法任务ID"}
    if act == "unpublish":
        members = _pub.remove_from_suite(tid)
        return 200, {"ok": True, "id": tid, "suite_tasks": members}
    if _rec.busy():
        return 409, {"ok": False, "error": "录制进行中，等录制结束后再入库"}
    m = _rec.manifest(tid)
    stab = body.get("stability")
    if not stab:
        runs = _dryruns.list_runs(tid)
        if len(runs) >= 2:
            try:
                r = _stab.compare(_c2_task(tid) or {}, runs)
                stab = {"verdict": r.get("verdict"), "n_runs": r.get("n_runs"),
                        "counts": r.get("counts"), "gateable": _stab.gateable(r)}
            except Exception:
                stab = None
    rc, resp = _pub.publish(tid, {"stability": stab},
                            manifest=m, dryrun_count=_dryruns.count(tid))
    return rc, resp


def _api_testsets_dryrun_state():
    with _DR_LOCK:
        s = dict(_DR)
    if s.get("status") == "running" and s.get("started"):
        s["elapsed"] = round(time.time() - s["started"], 1)
    return s


HOME_BODY = r"""
<div class="wrap">
  <div class="pagehead"><h2>总览</h2>
    <span class="badge" id="envBadge">环境检测中…</span>
    <span class="sub" id="clock"></span>
  </div>
  <div class="grid kpis" id="kpis"></div>
<style>
.nodelist{display:flex;flex-direction:column;gap:4px}
.nrow{display:grid;grid-template-columns:20px 150px 70px 130px 1fr 1fr 1fr 70px;align-items:center;gap:10px;
  background:#fff;border:1px solid #e3ebf5;border-radius:8px;padding:8px 14px;position:relative;cursor:default}
.nrow:hover,.nrow:focus-within{border-color:#9bbdf3;background:#f8fbff;outline:none}
.nrow:focus-within .ndetail{display:block}
.ndetail{display:none;position:absolute;left:10px;right:10px;top:calc(100% - 4px);z-index:40;background:#fff;border:1px solid #d9e2ec;color:#1b2a4a;
  border-radius:8px;padding:10px 12px;font-size:12.5px;line-height:1.9;box-shadow:0 8px 22px rgba(15,28,46,.25)}
.nrow:hover .ndetail{display:block}
</style>
  <style>
.sectbox{background:#fff;border:1px solid #dfe7f2;border-radius:14px;padding:20px 24px 22px;
  box-shadow:0 3px 14px rgba(30,90,168,.08);margin-bottom:22px}
.sectbox > h2.sect{margin:0 0 16px;border-left:4px solid #1d4ed8;border-bottom:none;padding:0 0 0 11px}
.sectbox .panel{box-shadow:none;border-color:#e9eef7}
.dleg{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12.5px;color:#3d4f76;margin-top:6px}
.dleg span{display:inline-flex;align-items:center;gap:5px}
.dleg i{width:10px;height:10px;border-radius:3px;display:inline-block}
</style>
<div class="sectbox">
<h2 class="sect">节点资源 <span class="mut" style="font-size:13px;font-weight:400">悬停查看磁盘与容器明细</span><span id="nselWrap" style="float:right"></span></h2>
  <div id="nodes" class="nodelist"></div>
  
<div class="grid" style="grid-template-columns:1fr 1fr;margin-top:10px">
  <div class="panel">
    <h3>测试资产 <span class="mut" style="font-size:12px;font-weight:400">题目与测试套件</span></h3>
    <div style="display:flex;gap:6px 18px;font-size:13.5px;align-items:baseline">
      <span>测试题目 <b style="font-size:19px;color:#1d4ed8" id="tsTaskN">—</b> 道</span>
      <span>测试套件 <b style="font-size:19px;color:#1d4ed8" id="tsSuiteN">—</b> 个</span>
    </div>
    <div id="tsDonut" style="display:flex;align-items:center;gap:14px;margin-top:8px"></div>
  </div>
  <div class="panel">
    <h3>测试执行汇总 <span class="mut" style="font-size:12px;font-weight:400">全历史</span></h3>
    <div id="tsKpi" style="font-size:13.5px;margin-bottom:6px">加载中…</div>
    <div id="tsBars"></div>
    <div id="tsRecent" style="font-size:12.5px;margin-top:6px"></div>
  </div>
</div>
</div>
<div class="sectbox">
<h2 class="sect">CPU 使用率趋势（最近 6 小时）</h2>
  <div class="panel">
    <div class="legend" id="legend"></div>
    <div id="chart"></div>
  </div>
  </div>
<div class="sectbox">
<h2 class="sect">服务健康状态 <small class="mut" id="refreshAt"></small></h2>
  <div class="grid svcs" id="svcs"></div>
</div>
</div>
<script>
"use strict";
const $=id=>document.getElementById(id);
const state={kb:null};

/* ---- KPI 卡 ---- */
function kpi(v,label,ok,color){
  return `<div class="kpi">${ok===false?'<span class="dot bad"></span>':'<span class="dot"></span>'}
    <b style="${color?'color:'+color:''}">${v}</b><small>${label}</small></div>`;
}

/* ---- 节点卡 ---- */
function bar(label,val){
  if(val<0||isNaN(val)) return `<div class="bl"><span>${label}</span><span>--</span></div><div class="bar"><i style="width:0"></i></div>`;
  const cls=val>85?'c':val>60?'w':'';
  return `<div class="bl"><span>${label}</span><span>${val}%</span></div><div class="bar"><i class="${cls}" style="width:${Math.min(val,100)}%"></i></div>`;
}
function miniBar(pct, color){
  const p = Math.max(0, Math.min(pct, 100));
  return `<span style="display:inline-block;width:46px;height:6px;background:#eef2f8;border-radius:3px;vertical-align:middle;margin-right:5px"><span style="display:block;height:6px;border-radius:3px;background:${color||"#1d4ed8"};width:${p}%"></span></span>`;
}
function nodeRow(n){
  const upColor = n.up ? "var(--ok)" : "var(--bad)";
  const conts = (n.containers && n.containers.length) ? n.containers.join(" / ") : "（无容器）";
  return `<div class="nrow" tabindex="0" aria-label="${n.name} ${n.role_cn}，CPU ${n.cpu}%，内存 ${n.mem}%，磁盘 ${n.disk}%，容器 ${n.containers ? n.containers.length : 0} 个">
    <span class="st" style="width:8px;height:8px;border-radius:50%;background:${upColor};display:inline-block"></span>
    <span style="font-weight:600;color:#1b2a4a">${n.name}</span>
    <span class="role" style="font-size:11px">${n.role_cn}</span>
    <span class="mut" style="font-size:12.5px">${n.ip}</span>
    <span style="font-size:12.5px">CPU ${miniBar(n.cpu)}<b>${n.cpu}%</b></span>
    <span style="font-size:12.5px">内存 ${miniBar(n.mem, "#12b76a")}<b>${n.mem}%</b></span>
    <span style="font-size:12.5px">磁盘 ${miniBar(n.disk, "#f4a100")}<b>${n.disk}%</b></span>
    <span class="mut" style="font-size:12.5px">容器 <b>${n.containers ? n.containers.length : 0}</b></span>
    <div class="ndetail">
      <b>${n.name}</b>（${n.role_cn} · ${n.ip}）load ${n.load} · 磁盘已用 ${n.disk}%<br>
      <span style="color:#68789b">容器（${n.containers ? n.containers.length : 0}）：</span>${conts}
    </div>
  </div>`;
}

/* ---- 趋势图(SVG)：COLORS 由拓扑派生（运行时注入），节点名不硬编码 ---- */
const COLORS=__NODE_COLORS__;
/* v3.8 效果升级：蓝系明度阶梯 + 底纹渐变 + 首序列面积填充 */
const PALETTE=["#1d4ed8","#12b76a","#f4a100","#9b5cf6","#e5484d","#0ea5e9","#d6409f","#6b7280"];
let CHART_TS = [];
function fmtT(t){ const d=new Date(t*1000); return ("0"+d.getHours()).slice(-2)+":"+("0"+d.getMinutes()).slice(-2); }
function drawChart(series, ts){
  CHART_TS = ts || [];
  const W=1200,H=230,P={l:40,r:14,t:12,b:30};
  let s=""; const keys=Object.keys(series);
  const gid="g"+Math.abs(keys.join("").split("").reduce((a,c)=>a+c.charCodeAt(0),0));
  const n=Math.max(...keys.map(k=>series[k].length),1);
  const vmax=Math.max(...keys.map(k=>Math.max(...series[k])),0);
  const nice=[1,2,5,10,20,25,50,100,200];
  const top=Math.max(nice.find(v=>v>=vmax*1.08)??Math.ceil(vmax*1.08),1);
  const dec=top<=5?1:0;
  const x=i=>P.l+i*(W-P.l-P.r)/Math.max(n-1,1);
  const y=v=>P.t+(H-P.t-P.b)*(1-Math.min(Math.max(v,0),top)/top);
  s+=`<defs><linearGradient id="${gid}" x1="0" y1="0" x2="0" y2="1">`+
     `<stop offset="0" stop-color="#1d4ed8" stop-opacity=".14"/><stop offset="1" stop-color="#1d4ed8" stop-opacity="0"/></linearGradient>`+
     `<linearGradient id="${gid}b" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#f7faff"/><stop offset="1" stop-color="#eef3fa"/></linearGradient></defs>`;
  s+=`<rect x="${P.l}" y="${P.t}" width="${W-P.l-P.r}" height="${H-P.t-P.b}" fill="url(#${gid}b)" rx="6"/>`;
  for(let g=0;g<=4;g++){const v=top*g/4;
    s+=`<line x1="${P.l}" y1="${y(v)}" x2="${W-P.r}" y2="${y(v)}" stroke="${g===0?"#d5deeb":"#e7edf6"}" stroke-width="1"/>`+
       `<text x="${P.l-7}" y="${y(v)+4}" font-size="10" fill="#8fa3c8" text-anchor="end">${v.toFixed(dec)}%</text>`;}
  if(CHART_TS.length>1){
    const ticks=[0,Math.floor(n/3),Math.floor(2*n/3),n-1];
    for(const ti of ticks){ if(CHART_TS[ti]===undefined)continue;
      s+=`<text x="${x(ti)}" y="${H-6}" font-size="10" fill="#8fa3c8" text-anchor="middle">${fmtT(CHART_TS[ti])}</text>`; }
  }
  keys.forEach((k,idx)=>{
    const arr=series[k]; if(!arr.length)return;
    const c=COLORS[k]||PALETTE[idx%PALETTE.length];
    const pts=arr.map((v,i)=>`${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(" ");
    if(idx===0){s+=`<polygon points="${P.l},${y(0)} ${pts} ${x(arr.length-1).toFixed(1)},${y(0)}" fill="url(#${gid})" stroke="none"/>`;}
    s+=`<polyline points="${pts}" fill="none" stroke="${c}" stroke-width="${idx===0?2.4:1.8}" stroke-linecap="round" stroke-linejoin="round"/>`;
  });
  s+=`<line id="hvline" x1="0" y1="${P.t}" x2="0" y2="${H-P.b}" stroke="#1d4ed8" stroke-width="1" stroke-dasharray="3 3" visibility="hidden"/>`;
  s+=`<rect x="${P.l}" y="${P.t}" width="${W-P.l-P.r}" height="${H-P.t-P.b}" fill="transparent" id="hvrect"/>`;
  $("chart").innerHTML=`<div style="position:relative"><svg id="hvsvg" viewBox="0 0 ${W} ${H}" style="width:100%;height:auto">${s}</svg>`+
    `<div id="hvtip" style="display:none;position:absolute;pointer-events:none;background:#fff;border:1px solid #d9e2ec;color:#1b2a4a;border-radius:8px;padding:8px 10px;font-size:12px;z-index:50;white-space:nowrap"></div></div>`;
  $("legend").innerHTML=keys.map((k,idx)=>`<span><i style="background:${COLORS[k]||PALETTE[idx%PALETTE.length]}"></i>${k}</span>`).join("");
  bindHover("hvsvg","hvrect","hvtip",series,CHART_TS,x,y,P,W,H,keys);
}
function bindHover(svgId, rectId, tipId, series, ts, x, y, P, W, H, keys){
  const svg=document.getElementById(svgId), rect=document.getElementById(rectId), tip=document.getElementById(tipId);
  if(!svg||!rect||!tip)return;
  const line=svg.querySelector("#hvline");
  rect.addEventListener("mousemove",(ev)=>{
    const r=svg.getBoundingClientRect();
    const mx=(ev.clientX-r.left)*(W/r.width);
    const n=Math.max(...keys.map(k=>series[k].length),1);
    let i=Math.round((mx-P.l)/((W-P.l-P.r)/Math.max(n-1,1)));
    i=Math.max(0,Math.min(i,n-1));
    if(line){line.setAttribute("x1",x(i));line.setAttribute("x2",x(i));line.setAttribute("visibility","visible");}
    if(tip){
      let html = ts&&ts[i] ? "<b>"+fmtT(ts[i])+":00</b><br>" : "";
      for(const k of keys){ const v=series[k][i]; if(v===undefined)continue;
        html+=`<span style="color:${COLORS[k]||"#cfe3ff"}">●</span> ${k}: <b>${v}</b><br>`; }
      tip.innerHTML=html; tip.style.display="block";
      const pv=svg.parentElement.getBoundingClientRect();
      let tx=(ev.clientX-pv.left)+14;
      if(tx+180>pv.width) tx=(ev.clientX-pv.left)-190;
      tip.style.left=tx+"px"; tip.style.top=(ev.clientY-pv.top-10)+"px";
    }
  });
  rect.addEventListener("mouseleave",()=>{ if(line)line.setAttribute("visibility","hidden"); if(tip)tip.style.display="none"; });
}

/* ---- 服务健康卡 ---- */
function svcCard(s){
  return `<a class="svc" ${s.link?`href="${s.link}" target="_blank"`:''} style="${s.link?'':'cursor:default'}">
    <span class="st ${s.ok?'ok':'bad'}"></span><div><b>${s.name}</b>
    <small>${s.node} · ${s.detail}</small></div></a>`;
}

/* ---- 知识库语料 KPI（T3：知识库在总览可见；组件未装则自动隐藏） ---- */
async function refreshKb(){
  try{
    const j=await (await fetch("/api/kb/list")).json();
    if(j.error){state.kb=null;return;}
    const docs=j.docs||[];
    state.kb={docs:docs.length,chunks:docs.reduce((a,d)=>a+(d.chunks||0),0)};
  }catch(e){state.kb=null;}
}

/* ---- 环境徽标（与部署向导 /api/env 同源，经 /api/wiz 同源代理） ---- */
async function refreshEnv(){
  const b=$("envBadge");
  try{
    const j=await (await fetch("/api/wiz")).json();
    if(!j.ok) throw 0;
    const e=j.env||{};
    const map={fresh:["fresh · 裸系统","w"],deployed:["deployed · 已部署","ok"],partial:["partial · 残留态","bad"]};
    const m=map[e.tier]||[e.tier||"未知","w"];
    b.textContent="环境："+m[0]+" · 向导 "+(e.version||"?");
    b.className="badge "+m[1];
  }catch(e){b.textContent="部署向导未响应";b.className="badge bad";}
}

/* ---- 数据刷新 ---- */
async function refresh(){
  try{
    const ov=await (await fetch("/api/overview")).json();
    const s=ov.summary;
    let kpis=
      kpi(`${s.svc_up}<span style="font-size:14px;color:var(--mut)"> / ${s.svc_total}</span>`,"在线服务",s.svc_up===s.svc_total)+
      kpi(`${s.node_up}<span style="font-size:14px;color:var(--mut)"> / ${s.node_total}</span>`,"节点在线",s.node_up===s.node_total)+
      kpi(s.containers,"运行容器总数")+
      kpi((ov.nodes.reduce((a,n)=>a+(n.cpu>0?n.cpu:0),0)/Math.max(ov.nodes.filter(n=>n.cpu>0).length,1)).toFixed(1)+"<span style='font-size:14px;color:var(--mut)'> %</span>","集群平均 CPU");
    if(state.kb) kpis+=kpi(`${state.kb.docs}<span style="font-size:14px;color:var(--mut)"> 篇 / ${state.kb.chunks} 块</span>`,"知识库语料");
    $("kpis").innerHTML=kpis;
    _OV_NODES = ov.nodes||[];
    const ALL = ov.nodes||[];
    const selW = $("nselWrap");
    if(ALL.length>8 && !selW.innerHTML){
      selW.innerHTML = '<select id="nsel" onchange="renderNodes()" style="font-size:13px;padding:3px 8px;border:1px solid #d9e2ec;border-radius:6px"></select>';
    }
    if(ALL.length<=8) selW.innerHTML="";
    renderNodes();
    $("svcs").innerHTML=ov.services.map(svcCard).join("");
    $("refreshAt").textContent="· 更新于 "+new Date(ov.ts*1000).toLocaleTimeString();
  }catch(e){ console.error(e); }
}
let _OV_NODES = [];
function renderNodes(){
  const sel = document.getElementById("nsel");
  const pick = sel && sel.value && sel.value !== "__all__" ? sel.value : null;
  const list = pick ? _OV_NODES.filter(n => n.name === pick) : _OV_NODES;
  $("nodes").innerHTML = list.map(nodeRow).join("");
  if(sel && _OV_NODES.length>8){
    const cur = sel.value;
    sel.innerHTML = '<option value="__all__">全部节点（'+_OV_NODES.length+'）</option>' +
      _OV_NODES.map(n=>`<option value="${n.name}" ${n.name===cur?"selected":""}>${n.name}</option>`).join("");
  }
}
async function loadTestSummary(){
  try{
    const d = await (await fetch("/api/home/tests")).json();
    $("tsTaskN").textContent = d.task_count;
    $("tsSuiteN").textContent = d.suite_count;
    drawDonut("tsDonut", d.type_dist||{}, d.task_count);
    drawBars("tsBars", d.recent||[]);
    const pr = d.pass_rate||0;
    const prColor = pr>=90 ? "#12b76a" : (pr>=70 ? "#f4a100" : "#e5484d");
    $("tsKpi").innerHTML = `<span style="font-size:28px;font-weight:700;color:${prColor}">${pr}%</span> <span class="mut">总体通过率</span> · 累计跑测 <b>${d.report_count}</b> 次 · 用例 <b>${d.total_cases}</b> 条 · 通过 <b>${d.passed_cases}</b> 条`;
    $("tsRecent").innerHTML = "悬停柱形查看每次跑测明细";
  }catch(e){ console.error(e); }
}
const TCOLORS = ["#1d4ed8","#12b76a","#f4a100","#9b5cf6","#e5484d","#0ea5e9","#d6409f","#6b7280","#7fa8c9","#b085f5"];
const TD = {"tool":"工具调用","retrieval":"知识检索","creative":"生成创作","multi_turn":"多轮对话","needle":"长文检索","instruction":"指令遵循","office":"office 处理","ops":"运维操作","robust":"鲁棒性","other":"其他"};
function drawDonut(elId, dist, total){
  const el = document.getElementById(elId);
  const keys = Object.keys(dist).sort((a,b)=>dist[b]-dist[a]);
  const sum = keys.reduce((a,k)=>a+dist[k],0) || 1;
  const R=88, C=2*Math.PI*R, SW=34;
  let off=0, segs="";
  keys.forEach((k,idx)=>{
    const frac=dist[k]/sum, len=frac*C;
    segs+=`<circle r="${R}" cx="120" cy="120" fill="none" stroke="${TCOLORS[idx%TCOLORS.length]}" stroke-width="${SW}"`+
      ` stroke-dasharray="${len} ${C-len}" stroke-dashoffset="${-off}" data-k="${TD[k]||k}" data-v="${dist[k]}" data-p="${(frac*100).toFixed(1)}"`+
      ` style="cursor:pointer;transition:stroke-width .15s" onmouseenter="donutHi(this,${dist[k]},'${(TD[k]||k).replace(/'/g,"")}',${(frac*100).toFixed(1)},${total})" onmouseleave="donutLo(this)"/>`;
    off+=len;
  });
  el.innerHTML = `<svg width="240" height="240" viewBox="0 0 240 240">${segs}`+
    `<text x="120" y="112" text-anchor="middle" font-size="32" font-weight="700" fill="#1b2a4a" id="dnN">${total}</text>`+
    `<text x="120" y="138" text-anchor="middle" font-size="13" fill="#8fa3c8" id="dnT">题目总数</text></svg>`+
    `<div class="dleg" style="flex-direction:column;align-items:flex-start;gap:9px;font-size:13.5px">${keys.map((k,idx)=>`<span><i style="background:${TCOLORS[idx%TCOLORS.length]}"></i>${TD[k]||k} <b>${dist[k]}</b></span>`).join("")}</div>`;
}
function donutHi(el, v, name, pct, total){
  el.setAttribute("stroke-width", 38);
  document.getElementById("dnN").textContent = v;
  document.getElementById("dnT").textContent = name+" · "+pct+"%";
}
function donutLo(el){
  el.setAttribute("stroke-width", 34);
  const d = el.closest("svg"); if(!d)return;
  const n=d.querySelector("#dnN"), t=d.querySelector("#dnT");
  if(n) n.textContent = el.getAttribute("data-k") ? (n.dataset.orig||n.textContent) : n.textContent;
}
function drawBars(elId, recent){
  const el = document.getElementById(elId);
  const rows = (recent||[]).slice().reverse();
  if(!rows.length){ el.innerHTML = '<span class="mut">暂无跑测记录</span>'; return; }
  const W=430,H=150,P={l:8,r:8,t:10,b:26};
  const bw=Math.min(26,(W-P.l-P.r)/rows.length*0.6);
  const vmax=Math.max(...rows.map(r=>r.total),1);
  const step=(W-P.l-P.r)/rows.length;
  let s=`<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto">`;
  rows.forEach((r,i)=>{
    const bx=P.l+i*step+(step-bw)/2;
    const hp=(H-P.t-P.b)*(r.pass/Math.max(r.total,1));
    const hf=(H-P.t-P.b)*((r.total-r.pass)/Math.max(r.total,1));
    s+=`<g class="bar" data-i="${i}" style="cursor:pointer">
      <rect x="${bx}" y="${P.t}" width="${bw}" height="${H-P.t-P.b}" fill="#f2f6fc" rx="2"/>
      <rect x="${bx}" y="${P.t+(H-P.t-P.b)-hp-hf}" width="${bw}" height="${hp}" fill="#12b76a" rx="2"/>
      <rect x="${bx}" y="${P.t+(H-P.t-P.b)-hf}" width="${bw}" height="${hf}" fill="#e5484d" rx="2"/>
      <text x="${bx+bw/2}" y="${H-14}" font-size="9" fill="#8fa3c8" text-anchor="middle">${(r.started||"").slice(4,8)}</text>
    </g>`;
  });
  s+=`<line x1="${P.l}" y1="${H-P.b}" x2="${W-P.r}" y2="${H-P.b}" stroke="#d5deeb"/>`;
  s+=`<rect id="barhv" width="${bw}" height="${H-P.t-P.b}" fill="rgba(29,78,216,.08)" rx="2" visibility="hidden"/>`;
  s+=`</svg>`;
  el.innerHTML=s;
  const svg=el.querySelector("svg"), hv=el.querySelector("#barhv");
  svg.addEventListener("mousemove",(ev)=>{
    const r=svg.getBoundingClientRect();
    const mx=(ev.clientX-r.left)*(W/r.width);
    const i=Math.max(0,Math.min(rows.length-1,Math.floor((mx-P.l)/step)));
    const rr=rows[i];
    const bx=P.l+i*step+(step-bw)/2;
    hv.setAttribute("x",bx); hv.setAttribute("visibility","visible");
    const rate = rr.total? Math.round(rr.pass*100/rr.total) : 0;
    tipShow(elId, `<b>${rr.started}</b> · ${rr.suite}<br>通过 <b style="color:#12b76a">${rr.pass}</b> / ${rr.total}（${rate}%）`, ev, svg);
  });
  svg.addEventListener("mouseleave",()=>{ hv.setAttribute("visibility","hidden"); tipHide(elId); });
}
function tipShow(anchorId, html, ev, svg){
  let tip=document.getElementById(anchorId+"-tip");
  if(!tip){ tip=document.createElement("div"); tip.id=anchorId+"-tip";
    tip.style.cssText="display:none;position:fixed;background:#fff;border:1px solid #d9e2ec;color:#1b2a4a;border-radius:8px;padding:8px 10px;font-size:12px;z-index:99;white-space:nowrap;pointer-events:none";
    document.body.appendChild(tip); }
  tip.innerHTML=html; tip.style.display="block";
  tip.style.left=(ev.clientX+14)+"px"; tip.style.top=(ev.clientY-8)+"px";
}
function tipHide(id){ const t=document.getElementById(id+"-tip"); if(t)t.style.display="none"; }

async function refreshSeries(){
  try{
    const r=await (await fetch("/api/series")).json();
    drawChart(r.series||{}, r.ts_axis||[]);
  }catch(e){ console.error(e); }
}
setInterval(()=>{$("clock").textContent=new Date().toLocaleString();},1000);
$("clock").textContent=new Date().toLocaleString();
refresh(); refreshSeries(); refreshKb(); refreshEnv(); loadTestSummary();
setInterval(refresh,15000); setInterval(refreshSeries,60000); setInterval(loadTestSummary,60000);
setInterval(refreshKb,60000); setInterval(refreshEnv,30000);
</script>"""

OPS_BODY = r"""
<div class="wrap">
  <div class="pagehead"><h2>部署与运维</h2>
    <span class="sub">部署与重置统一在部署向导（:8300，独立服务）内完成；集群扩缩容见左侧「集群伸缩」二级菜单（在线，不影响部署状态）</span>
  </div>
  <div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(300px,1fr))">
    <div class="panel">
      <h3>部署向导（外跳）</h3>
      <div id="wizState" style="margin-bottom:10px"><span class="badge">探活中…</span></div>
      <a class="lnk" id="wizLink" href="#" target="_blank" style="display:block">
        <b>打开部署向导 :8300</b>
        <p>环境三态判别（fresh / deployed / partial）· 全新部署向导 · 轻量重置 L1 / 全量重置 L2 · 部署自检 13 项</p>
        <span class="go" id="wizVer">向导版本 —</span>
      </a>
      <div class="hint">外跳而非嵌入（T3 定案）：L2 全量重置会把 Portal 自身一并销毁，fresh 全新部署时 Portal 尚不存在——管理者与被管理者分离，重置与部署过程互不牵连。</div>
    </div>

    <div class="panel">
      <h3>TB2 通道控制台（外跳）</h3>
      <div id="tb2State" style="margin-bottom:10px"><span class="badge">探活中…</span></div>
      <a class="lnk" id="tb2Link" href="#" target="_blank" style="display:block">
        <b>打开 TB2 通道控制台 :8301</b>
        <p>TB2 权威测试集通道（4.2c）：通道配置界面化 · 单题 oracle/agent 试跑 · 保留集门禁一键核对 · 基线人工确认刷新</p>
        <span class="go" id="tb2Ver">控制台版本 —</span>
      </a>
      <div class="hint">TB2 资产（任务体 / uv 二进制 / 基线）是构建机本地状态，不随部署载荷走；本机装配资产后控制台才可执行，否则只读。</div>
    </div>

    <div class="panel">
      <h3>本页说明</h3>
      <p class="mut" style="line-height:1.9">部署拓扑、快捷入口与部署角色详情自 T3 起由原"服务导航 / 部署拓扑"页签迁入本页。环境状态与总览页徽标同源（向导 /api/env 三信号判别）。<br>操作入口仅此一处：上方外跳卡片。</p>
    </div>
  </div>
  <h2 class="sect">部署拓扑（四节点 + 外部 LLM 推理 API）</h2>
  <div class="panel"><div id="topo"></div></div>
  <h2 class="sect">快捷入口</h2>
  <div class="grid links" id="links"></div>
  <h2 class="sect">部署角色详情</h2>
  <div class="panel" style="padding:0;overflow:hidden">
    <table id="roleTable"></table>
  </div>
</div>
<script>
"use strict";
const $=id=>document.getElementById(id);
function lnkCard(l){
  return `<a class="lnk" href="${l.url}" target="_blank">
    <b>${l.name}</b><p>${l.desc}</p><span class="go">${l.go||"打开"} ↗</span></a>`;
}
async function loadOps(){
  try{
    const ov=await (await fetch("/api/overview")).json();
    $("links").innerHTML=ov.links.map(lnkCard).join("");
    $("roleTable").innerHTML=`<tr style="background:var(--code);text-align:left">
      ${["节点","角色","IP 地址","部署组件"].map(h=>`<th style="padding:12px 16px">${h}</th>`).join("")}</tr>`
      +ov.nodes.map(n=>`<tr><td style="padding:11px 16px"><b>${n.name}</b></td>
      <td style="padding:11px 16px"><span class="role" style="font-size:12px;color:var(--blue);background:var(--blue-l);border-radius:4px;padding:1px 8px">${n.role_cn}</span></td>
      <td style="padding:11px 16px;font-family:Consolas,monospace">${n.ip}</td>
      <td style="padding:11px 16px;color:var(--mut)">${n.comps}</td></tr>`).join("");
  }catch(e){ console.error(e); }
}

/* ---- 拓扑图（SVG 节点与调用链按 cluster.json 派生值服务端填充） ---- */
function drawTopo(){
  const S=`<svg viewBox="0 0 1240 __TOPO_VH__" style="width:100%;height:auto">
    <defs><marker id="ar" markerWidth="9" markerHeight="7" refX="8" refY="3.5" orient="auto"><polygon points="0 0,9 3.5,0 7" fill="#8fa3c8"/></marker></defs>
    <text x="620" y="34" font-size="14" fill="#98a6c4" text-anchor="middle">外部推理 API（独立任务线，LiteLLM 统一路由）</text>
    <g><rect x="490" y="48" rx="10" width="260" height="58" fill="#fff7ec" stroke="#f4a100" stroke-width="1.5" stroke-dasharray="5 4"/>
      <text x="620" y="72" font-size="14" font-weight="bold" fill="#9a6b00" text-anchor="middle">LLM 推理 API</text>
      <text x="620" y="92" font-size="12" fill="#9a6b00" text-anchor="middle">__LLM_TEXT__</text></g>
    <line x1="620" y1="106" x2="620" y2="150" stroke="#8fa3c8" stroke-width="1.5" marker-end="url(#ar)"/>
    __TOPO_BOXES_SVG__
    <line x1="475" y1="300" x2="475" y2="__CY0__" stroke="#8fa3c8" stroke-width="1.2" stroke-dasharray="4 3" transform="translate(145,0)"/>
    <g><rect x="340" y="__CY0__" rx="10" width="560" height="88" fill="#f6f8fc" stroke="#c9d4ea"/>
      <text x="360" y="__CY1__" font-size="13" font-weight="bold" fill="#1b2a4a">调用链</text>
      <text x="360" y="__CY2__" font-size="12" fill="#3d4f76">浏览器 → Portal(:8200) / Agent 控制台 → LangGraph 编排(:8000) → LiteLLM 网关(:4000)</text>
      <text x="360" y="__CY3__" font-size="12" fill="#3d4f76">→ LLM 推理 API(__LLM_IP__) / pgvector 检索(__DATA_NAME__) → 沙箱执行(__SBX_NAME__) → 结果回传</text>
      <text x="360" y="__CY4__" font-size="11" fill="#98a6c4">全链路 trace 上报 Langfuse(__OBS_NAME__)；主机指标经 node_exporter 汇聚 Prometheus</text></g>
  </svg>`;
  $("topo").innerHTML=S;
}

/* ---- 向导探活与外跳链接（经 /api/wiz 同源代理，不跨域） ---- */
async function loadWiz(){
  try{
    const j=await (await fetch("/api/wiz")).json();
    if(!j.ok) throw 0;
    const e=j.env||{};
    const map={fresh:["fresh · 裸系统，可全新部署","w"],deployed:["deployed · 已部署","ok"],partial:["partial · 残留态，仅放行全量重置","bad"]};
    const m=map[e.tier]||[e.tier||"未知","w"];
    $("wizState").innerHTML='<span class="badge '+m[1]+'">环境：'+m[0]+'</span> <span class="mut">台账组件 '+(e.ledger_components||0)+' · 容器 '+(e.containers||0)+'</span>';
    $("wizVer").textContent="向导版本 "+(e.version||"—")+(e.cluster?(" · cluster "+e.cluster):"");
    $("wizLink").href="http://"+location.hostname+":8300";
  }catch(err){
    $("wizState").innerHTML='<span class="badge bad">部署向导未响应（:8300）</span>';
    $("wizVer").textContent="—";
  }
}
/* ---- TB2 通道控制台探活与外跳链接（:8301，经 /api/tb2 同源代理） ---- */
var tb2Retry=null;
async function loadTb2(){
  // 外跳链接与探活解耦：探测失败不代表控制台没了，按钮必须始终可点
  var lk=$("tb2Link");
  if(lk) lk.href="http://"+location.hostname+":8301";
  try{
    const j=await (await fetch("/api/tb2",{cache:"no-store"})).json();
    if(!j.ok) throw new Error(j.error||"probe not ok");
    const e=j.env||{};
    $("tb2State").innerHTML='<span class="badge '+(e.ready?'ok':'w')+'">'+(e.ready?'通道就绪':'未就绪')+'</span> <span class="mut">任务 '+(e.task_count||0)+' 题 · oracle 锚点 '+(e.oracle_anchors||0)+'</span>';
    $("tb2Ver").textContent="控制台 "+(j.version||"—");
    if(tb2Retry){ clearInterval(tb2Retry); tb2Retry=null; }
  }catch(err){
    var msg=String((err&&err.message)||"").replace(/[<>"]/g,"");
    $("tb2State").innerHTML='<span class="badge bad" title="'+msg+'">TB2 控制台未响应（:8301）</span>';
    $("tb2Ver").textContent="—";
    if(!tb2Retry) tb2Retry=setInterval(loadTb2,20000);   // 失败每 20s 自愈重试
  }
}
drawTopo(); loadOps(); loadWiz(); loadTb2(); setInterval(loadTb2, 30000);
</script>"""

CONSOLE_BODY = r"""
<div class="console-wrap" id="conWrap">
  <iframe id="chatFrame" src="/chatui_app" title="Agent 控制台"></iframe>
  <div class="kbd-resizer" id="kbdResizer" title="拖拽调整面板宽度（双击恢复默认）"></div>
  <aside class="kbd" id="kbDrawer">
    <div class="kbd-head"><b id="drawerTitle">知识库检索</b><button class="mini ghost" onclick="toggleKb()">收起</button></div>
    <div class="dtabs">
      <button class="dtab on" data-dt="kb" onclick="switchDrawer('kb')">知识库检索</button>
      <button class="dtab" data-dt="art" onclick="switchDrawer('art')">产物下载</button>
    </div>
    <div id="paneKb">
      <div class="row" style="margin-bottom:8px">
        <input type="text" id="kq" placeholder="检索知识库…" style="flex:1;min-width:0">
        <button class="mini" onclick="kbSearch()">查询</button>
      </div>
      <div id="kbOut" class="mut" style="font-size:12px;line-height:1.7">对话中可随时在此检索知识库要点并复制到对话。</div>
    </div>
    <!-- v3.55：Agent 产物（沙箱工作区，跨节点经 ssh 列举） -->
    <div id="paneArt" hidden>
      <div class="art-head">
        <span class="cnt" id="artCnt">加载中…</span>
        <button class="mini ghost" style="margin-left:auto" onclick="loadArtifacts()">刷新</button>
      </div>
      <div class="mut" style="font-size:11.5px;line-height:1.6">Agent 生成的 pptx / html / docx / xlsx / 图片等文件，点击即可下载到本地查看。目录：<span id="artWhere" class="mono">—</span></div>
      <div id="artOut"></div>
    </div>
  </aside>
</div>
<button class="kb-fab" id="kbFab" onclick="toggleKb()">知识库检索</button>
<script>
"use strict";
/* ---- v3.55 产物抽屉 ---- */
// console 页作用域内无统一转义函数（escHtml 只存在于测试集页），此处自建一个
function escA(s){return String(s==null?"":s).replace(/&/g,"&amp;").replace(/</g,"&lt;")
  .replace(/>/g,"&gt;").replace(/"/g,"&quot;");}
function switchDrawer(which){
  const isArt=which==="art";
  document.querySelectorAll(".dtab").forEach(b=>b.classList.toggle("on",b.dataset.dt===which));
  document.getElementById("paneKb").hidden=isArt;
  document.getElementById("paneArt").hidden=!isArt;
  document.getElementById("drawerTitle").textContent=isArt?"产物下载":"知识库检索";
  document.getElementById("kbFab").textContent=isArt?"产物下载":"知识库检索";
  if(isArt) loadArtifacts();
}
function fmtSize(n){
  if(n==null) return "";
  if(n<1024) return n+" B";
  if(n<1048576) return (n/1024).toFixed(1)+" KB";
  return (n/1048576).toFixed(1)+" MB";
}
async function loadArtifacts(){
  const out=document.getElementById("artOut");
  const cnt=document.getElementById("artCnt");
  cnt.textContent="加载中…"; out.innerHTML="";
  try{
    const r=await fetch("/api/artifacts");
    const j=await r.json();
    document.getElementById("artWhere").textContent=(j.root||"")+"（"+(j.where||"")+"）";
    const items=j.items||[];
    cnt.textContent="共 "+items.length+" 个产物";
    if(!items.length){ out.innerHTML='<div class="mut" style="margin-top:10px;font-size:12px">暂无产物。让 Agent 生成 pptx / html / 文档后再来刷新。</div>'; return; }
    out.innerHTML=items.map(it=>`<div class="art-item" title="${escA(it.rel)}">
      <span class="an">${escA(it.name)}</span>
      <a class="ghost" href="/api/artifact/download?path=${encodeURIComponent(it.rel)}" download>下载</a>
      <a class="ghost" href="javascript:void(0)" style="color:#c53030" data-del="${encodeURIComponent(it.rel)}" data-name="${escA(it.name)}">删除</a>
      <span class="am">${fmtSize(it.size)}${it.mtime?" · "+escA(it.mtime):""}</span>
    </div>`).join("");
  }catch(e){
    cnt.textContent="加载失败";
    out.innerHTML='<div class="mut" style="margin-top:10px;font-size:12px;color:#c53030">'+
      escA("列举失败："+(e&&e.message||e))+"</div>";
  }
}
document.getElementById("artOut").addEventListener("click", async ev=>{
  const a=ev.target.closest("a[data-del]");
  if(!a) return;
  ev.preventDefault();
  const name=a.getAttribute("data-name")||a.getAttribute("data-del");
  if(!confirm("确认删除产物「"+name+"」？删除后不可恢复。")) return;
  try{
    const r=await fetch("/api/artifact/delete",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({path:decodeURIComponent(a.getAttribute("data-del"))})});
    const j=await r.json().catch(()=>({}));
    if(r.ok && j.ok){ loadArtifacts(); }
    else{ alert("删除失败："+(j.error||("HTTP "+r.status))); }
  }catch(e){ alert("删除失败："+(e&&e.message||e)); }
});
function toggleKb(){
  const w=document.getElementById("conWrap");
  w.classList.toggle("kbhide");
  document.getElementById("kbFab").style.display=w.classList.contains("kbhide")?"block":"none";
  requestAnimationFrame(applyKbdWidth);   // 收起/展开后重算（iframe flex 需重排）
}
/* ---- v3.55 侧板宽度可拖拽 ---- */
const KBD_W_KEY="kbd-width", KBD_DEF=420, KBD_MIN=240, KBD_MAX=720;
function kbdStoredWidth(){
  try{
    const v=parseInt(localStorage.getItem(KBD_W_KEY),10);
    if(v>=KBD_MIN && v<=KBD_MAX) return v;
  }catch(e){}
  return (window.innerWidth<1100) ? 300 : KBD_DEF;
}
function applyKbdWidth(px){
  const d=document.getElementById("kbDrawer");
  if(!d) return;
  const w=Math.max(KBD_MIN, Math.min(KBD_MAX, px||kbdStoredWidth()));
  d.style.width=w+"px";
  try{ localStorage.setItem(KBD_W_KEY, String(w)); }catch(e){}
}
(function initKbdResizer(){
  const rz=document.getElementById("kbdResizer");
  const wrap=document.getElementById("conWrap");
  const drawer=document.getElementById("kbDrawer");
  if(!rz || !wrap || !drawer) return;
  applyKbdWidth(kbdStoredWidth());
  let dragging=false;
  const onDown=e=>{
    dragging=true;
    wrap.classList.add("resizing");
    e.preventDefault();
  };
  const onMove=e=>{
    if(!dragging) return;
    // 用视口坐标推算：侧板右边界 = wrap 右边界 - (clientX 相对 wrap 左边的距离)
    const r=wrap.getBoundingClientRect();
    const xInWrap=Math.max(0, Math.min(r.width, e.clientX - r.left));
    applyKbdWidth(r.width - xInWrap);
  };
  const onUp=()=>{
    if(!dragging) return;
    dragging=false;
    wrap.classList.remove("resizing");
  };
  rz.addEventListener("mousedown", onDown);
  document.addEventListener("mousemove", onMove);
  document.addEventListener("mouseup", onUp);
  // 双击恢复默认宽度
  rz.addEventListener("dblclick", ()=>{ applyKbdWidth(KBD_DEF); });
  // 窗口尺寸变化时钳制到合法范围
  window.addEventListener("resize", ()=>{ if(!dragging) applyKbdWidth(drawer.offsetWidth); });
})();
__KBDJS__
</script>"""

_KBD_JS_OK = r"""
async function kbSearch(){
  const q=document.getElementById("kq").value.trim();if(!q)return;
  const out=document.getElementById("kbOut");out.textContent="检索中…";
  try{
    const r=await fetch("/api/kb/search",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({query:q,k:3})});
    const j=await r.json();
    if(!j.ok){out.textContent=j.error||"检索失败";return;}
    const hits=j.hits||[];
    if(!hits.length){out.textContent="未找到相关内容（低于相关度阈值）。";return;}
    out.innerHTML=hits.map(h=>`<div class="khit"><b>${h.score}</b>
      <div class="kt">${h.source_path.split("/").pop()} · chunk#${h.chunk_index}</div>
      <div>${h.content.slice(0,280).replace(/</g,"&lt;")}${h.content.length>280?"…":""}</div>
      <a onclick="navigator.clipboard.writeText(this.parentNode.querySelector('div:nth-of-type(2)').textContent)">复制全文</a></div>`).join("");
  }catch(e){out.textContent="检索异常："+e;}
}
document.getElementById("kq").addEventListener("keydown",e=>{if(e.key==="Enter")kbSearch();});"""

_KBD_JS_NO = ('document.getElementById("kbOut").textContent='
              '"知识库组件未安装：请在部署与运维页打开向导安装 knowledge 组件后使用。";')

# ---- 拓扑注入：架构图 SVG 节点与调用链文字按 cluster.json 派生值填充 ----
_ROLE_LINES = {"orch": ["LiteLLM 网关 :4000", "LangGraph 编排 :8000", "bge Embedding :8081"],
               "data": ["PostgreSQL+pgvector :5432", "Redis :6379"],
               "sandbox": ["sandbox-runner :8100", "沙箱容器池(只读+资源限额)"],
               "obs": ["Langfuse :%s · Grafana :3300" % LF_PORT_DISP, "Prometheus :9090 · Locust :8089"]}
_ROLE_FILL = {"orch": ("#f3f8ff", "#1e5eff"), "data": ("#f4fbf7", "#12b76a"),
              "sandbox": ("#fdf8f1", "#f4a100"), "obs": ("#f9f6ff", "#9b5cf6")}
# v3.8：动态拓扑布局——任意节点数（每行 4 槽，自动折行），连线与画布高度随行数派生
_TOPO_COLS = 4
_TOPO_W = 270
_TOPO_GAP = 40


def _topo_rows():
    return max(1, (len(NODES) + _TOPO_COLS - 1) // _TOPO_COLS)


def _topo_box_xy(i):
    row, col = i // _TOPO_COLS, i % _TOPO_COLS
    return 30 + col * (_TOPO_W + _TOPO_GAP), 150 + row * 190


def topo_extra_h():
    """SVG 需要的额外高度（第二行起每行 190px）"""
    return (_topo_rows() - 1) * 190


def _topo_boxes_svg():
    parts = []
    for i, n in enumerate(NODES):
        x, y = _topo_box_xy(i)
        fill, stroke = _ROLE_FILL.get(n["role"], ("#f6f8fc", "#8fa3c8"))
        lines = _ROLE_LINES.get(n["role"], [])
        h = len(lines) * 18 + 64
        tx = x + 16
        tlines = "".join('<text x="%d" y="%d" font-size="11" fill="#3d4f76">%s</text>'
                         % (tx, y + 64 + j * 18, _esc(l)) for j, l in enumerate(lines))
        parts.append('<g><rect x="%d" y="%d" rx="10" width="%d" height="%d" fill="%s" stroke="%s" stroke-width="1.5"/>'
                     '<text x="%d" y="%d" font-size="15" font-weight="bold" fill="#1b2a4a">%s</text>'
                     '<text x="%d" y="%d" font-size="11" fill="#68789b">%s · %s</text>%s</g>'
                     % (x, y, _TOPO_W, h, fill, stroke, tx, y + 26, _esc(n["name"]), tx,
                        y + 44, _esc(n["role_cn"]), n["ip"], tlines))
    # 节点间调用流箭头：同行政向；行末到下行首 L 形折线
    for i in range(len(NODES) - 1):
        x1, y1 = _topo_box_xy(i)
        x2, y2 = _topo_box_xy(i + 1)
        my1, my2 = y1 + 40, y2 + 40
        if y1 == y2:
            parts.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#8fa3c8" stroke-width="1.5" marker-end="url(#ar)"/>'
                         % (x1 + _TOPO_W + 4, my1, x2 - 4, my2))
        else:
            parts.append('<path d="M %d %d L %d %d L %d %d L %d %d" fill="none" stroke="#8fa3c8" stroke-width="1.5" marker-end="url(#ar)"/>'
                         % (x1 + _TOPO_W // 2, y1 + 118, x1 + _TOPO_W // 2, y1 + 160,
                            x2 + _TOPO_W // 2, y2 - 42, x2 + _TOPO_W // 2, y2 - 4))
    return "".join(parts)


def h_mid(y):
    return 40


def _sbx_display():
    """调用链文字里的沙箱节点描述：多节点时列出全部"""
    sbx = [n["name"] for n in NODES if n["role"] == "sandbox"]
    if not sbx:
        return _N_SBX["name"]
    if len(sbx) == 1:
        return sbx[0]
    return "%s（%d 节点）" % (" / ".join(sbx), len(sbx))


def _topo_replace(s):
    """拓扑派生占位符统一填充（总览与部署运维页共用，cluster.json 权威）。"""
    return (s
            .replace("__LLM_TEXT__", _esc("%s · %s" % (LLM_NAME, LLM_HOST)))
            .replace("__LLM_IP__", _esc(LLM_HOST.split(":")[0]))
            .replace("__DATA_NAME__", _esc(_N_DATA["name"]))
            .replace("__SBX_NAME__", _esc(_sbx_display()))
            .replace("__OBS_NAME__", _esc(_N_OBS["name"]))
            .replace("__TOPO_BOXES_SVG__", _topo_boxes_svg())
            .replace("__TOPO_VH__", str(520 + topo_extra_h()))
            .replace("__CY0__", str(360 + topo_extra_h()))
            .replace("__CY1__", str(386 + topo_extra_h()))
            .replace("__CY2__", str(410 + topo_extra_h()))
            .replace("__CY3__", str(432 + topo_extra_h()))
            .replace("__CY4__", str(452 + topo_extra_h()))
            # v3.4：总览趋势图配色按拓扑节点名派生（循环调色板），测试节点节点折线可见、图例正确
            .replace("__NODE_COLORS__", json.dumps(
                {n["name"]: ("#1e5eff", "#12b76a", "#f4a100", "#9b5cf6",
                             "#e5484d", "#0ea5e9")[i % 6]
                 for i, n in enumerate(_TOPO["nodes"])})))


SETTINGS_BODY = r"""<div class="wrap">
  <div class="hd">
    <h1>系统配置</h1>
    <p class="sub">模型接入 · 技能管理 · 主机凭据。模型接入保存后可一键热生效（编排器只认 <code>agent-main</code> 别名，切换零改动）。</p>
  </div>

  <!-- ============ 1) 模型接入 ============ -->
  <section id="sec-model"  class="card">
    <div class="card-hd">
      <h2>模型接入</h2>
      <div class="hd-right">
        <span id="gw-st" class="pill">网关状态检测中…</span>
        <button class="btn ghost" onclick="loadModels()">刷新</button>
        <button class="btn primary" onclick="confirmApply()">应用生效</button>
        <button class="btn primary" onclick="openEp()">＋ 登记端点</button>
      </div>
    </div>
    <div class="hint" id="litellm-now"></div>
    <table class="tbl" id="ep-tbl">
      <thead><tr><th>名称</th><th>模型</th><th>API 地址</th><th>密钥</th><th>状态</th><th class="ta-c">操作</th></tr></thead>
      <tbody id="ep-tbody"><tr><td colspan="6" class="empty">加载中…</td></tr></tbody>
    </table>
    <div class="apply-bar" id="apply-bar" style="display:none">
      <div class="spin"></div><span id="apply-txt">应用中…</span>
      <pre id="apply-log" class="log"></pre>
    </div>

  </section>

  <!-- ============ 1.5) Portal 服务运维（v3.8，独立 section） ============ -->
  <section id="sec-portal"  class="card">
    <div class="card-hd">
      <h2>Portal 服务运维</h2>
      <div class="hd-right">
        <span class="pill">节点/拓扑展示在服务启动时注入，集群扩缩容后在此重启刷新</span>
        <button class="btn ghost" onclick="portalRestart(this)">重启 Portal 服务</button>
      </div>
    </div>
    <div class="hint">重启 Portal 网页服务（agent-portal）。重启期间页面短暂不可用，约 10 秒自动恢复；恢复后页面自动刷新。</div>
  </section>

  <!-- ============ 1.5) 编排器服务运维（v3.8，v3.8 独立成卡） ============ -->
  <section id="sec-orch"  class="card">
    <div class="card-hd">
      <h2>编排器服务运维</h2>
      <div class="hd-right">
        <span class="pill">配置保存后在此重启编排器生效；进行中任务会被中断</span>
        <button class="btn ghost" onclick="orchRestart(this)">重启编排器服务</button>
      </div>
    </div>
    <div style="padding:6px 16px 16px">
      <div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin:10px 0 4px">
        <strong>工具执行最大轮次</strong>
        <input id="trInput" type="number" min="1" max="50" style="width:110px;padding:7px 10px;border:1px solid #d9e2ec;border-radius:6px">
        <button class="btn ghost" onclick="trSave(this)">保存</button>
        <span class="hint">范围 1-50，默认 12：单任务最多工具执行轮数（plan→execute 循环）</span>
      </div>
      <div class="hint" id="trHint" style="margin-top:2px">保存后需点击右上角「重启编排器服务」生效。</div>
    </div>
  </section>
  <script>
  async function portalRestart(btn){
    if (!confirm("确认重启 Portal 服务？页面将短暂不可用，约 10 秒内自动恢复。")) return;
    btn.disabled = true; btn.textContent = "重启中…";
    try { await fetch("/api/portal/restart", {method: "POST"}); } catch (e) {}
    const t0 = Date.now();
    const iv = setInterval(async () => {
      if (Date.now() - t0 > 90000) { clearInterval(iv); btn.disabled = false; btn.textContent = "恢复超时，请手动刷新"; return; }
      try {
        const r = await fetch("/", {cache: "no-store"});
        if (r.ok) { clearInterval(iv); location.reload(); }
      } catch (e) {}
    }, 2000);
  }
  </script>
  <script>
  (function trInit(){
    fetch("/api/settings/tool_rounds").then(r=>r.json()).then(j=>{
      const el=document.getElementById("trInput"); if(el && j.value) el.value=j.value;
    }).catch(()=>{});
  })();
  async function trSave(btn){
    const v=parseInt(document.getElementById("trInput").value,10);
    if(!(v>=1 && v<=50)){ alert("请输入 1-50 的整数"); return; }
    btn.disabled=true; btn.textContent="保存中…";
    try{
      const r=await fetch("/api/settings/tool_rounds",{method:"POST",
        headers:{"Content-Type":"application/json"}, body:JSON.stringify({value:v})});
      const j=await r.json().catch(()=>({}));
      if(r.ok && j.ok){ document.getElementById("trHint").textContent="已保存为 "+j.value+"（重启编排器后生效）"; }
      else{ alert("保存失败："+(j.error||("HTTP "+r.status))); }
    }catch(e){ alert("保存失败："+e); }
    btn.disabled=false; btn.textContent="保存";
  }
  async function orchRestart(btn){
    if(!confirm("确认重启编排器服务（agent-orchestrator）？进行中的任务会被中断。")) return;
    btn.disabled=true; btn.textContent="重启中…";
    try{ await fetch("/api/orchestrator/restart",{method:"POST"}); }catch(e){}
    const t0=Date.now();
    const iv=setInterval(async()=>{
      if(Date.now()-t0>90000){ clearInterval(iv); btn.disabled=false; btn.textContent="恢复超时，请刷新重试"; return; }
      try{
        const r=await fetch("/api/orchestrator/health",{cache:"no-store"});
        const j=await r.json();
        if(j.ok){ clearInterval(iv); btn.disabled=false; btn.textContent="重启编排器服务"; alert("编排器已恢复，新配置已生效"); }
      }catch(e){}
    },2000);
  }
  </script>

  <!-- ============ 2) 技能管理 ============ -->
  <section id="sec-skills"  class="card">
    <div class="card-hd">
      <h2>技能管理</h2>
      <div class="hd-right">
        <span class="pill">技能 = 命中后注入 plan 的操作手册（SKILL.md 正文）</span>
        <button class="btn ghost" onclick="loadSkills()">刷新</button>
        <button class="btn primary" onclick="openSkill()">＋ 新建技能</button>
      </div>
    </div>
    <div class="hint">保存后自动重建 bge 向量——向量为空的技能永远不会被检索命中。</div>
    <table class="tbl" id="sk-tbl">
      <thead><tr><th>名称</th><th>描述（检索依据）</th><th>正文</th><th>向量</th><th>启用</th><th class="ta-c">操作</th></tr></thead>
      <tbody id="sk-tbody"><tr><td colspan="6" class="empty">加载中…</td></tr></tbody>
    </table>
      <div id="sk-pager"></div>
  </section>

  <!-- ============ 2.5) 用户管理（v3.7，admin） ============ -->
  <section id="sec-users"  class="card" id="card-users">
    <div class="card-hd">
      <h2>用户管理</h2>
      <div class="hd-right">
        <span class="pill">仅 admin 可见；登录会话 7 天</span>
        <button class="btn ghost" onclick="loadUsers()">刷新</button>
      </div>
    </div>
    <div class="hint">用户登录后，对话/产物/会话历史按身份隔离（v3.7）。admin 初始密码见 <code>/opt/agentstack/logs/admin_bootstrap.txt</code>。</div>
    <table class="tbl" id="us-tbl">
      <thead><tr><th>ID</th><th>用户名</th><th>角色</th><th>创建时间</th><th class="ta-c">操作</th></tr></thead>
      <tbody id="us-tbody"><tr><td colspan="5" class="empty">加载中…</td></tr></tbody>
    </table>
    <div style="display:flex;gap:8px;margin-top:10px;flex-wrap:wrap">
      <input id="us-name" placeholder="用户名（字母数字下划线）" style="padding:6px 8px;border:1px solid #c3d6ec;border-radius:6px;flex:1;min-width:140px">
      <input id="us-pw" placeholder="密码（≥6 位）" style="padding:6px 8px;border:1px solid #c3d6ec;border-radius:6px;flex:1;min-width:140px">
      <select id="us-role" style="padding:6px 8px;border:1px solid #c3d6ec;border-radius:6px">
        <option value="user">user</option><option value="admin">admin</option>
      </select>
      <button class="btn primary" onclick="createUser()">＋ 创建用户</button>
    </div>
  </section>

  <!-- ============ 3) 主机凭据 ============ -->
  <section id="sec-hosts"  class="card">
    <div class="card-hd">
      <h2>主机凭据</h2>
      <div class="hd-right">
        <span class="pill">对话中仍可临时提供主机与密码；此处为常用主机登记簿</span>
        <button class="btn ghost" onclick="loadHosts()">刷新</button>
        <button class="btn primary" onclick="openHost()">＋ 登记主机</button>
      </div>
    </div>
    <table class="tbl" id="hs-tbl">
      <thead><tr><th>名称</th><th>地址</th><th>端口</th><th>账号</th><th>密码</th><th>备注</th><th class="ta-c">操作</th></tr></thead>
      <tbody id="hs-tbody"><tr><td colspan="7" class="empty">加载中…</td></tr></tbody>
    </table>
  </section>

  <!-- ============ 4) 推理模式（v3.6 mock 化回环） ============ -->
  <section id="sec-infer"  class="card">
    <div class="card-hd">
      <h2>推理模式</h2>
      <div class="hd-right">
        <span id="inf-pill" class="pill">检测中…</span>
        <button class="btn ghost" onclick="loadInference()">刷新</button>
      </div>
    </div>
    <div class="hint">正常模式恒为<b>真实推理</b>。「模拟推理服务」是<b>特殊模式</b>：对话流量改走 fixture 剧本回放（仅供回环测试），默认关闭。切换需重启网关约 40-60 秒，期间对话不可用。</div>
    <div class="hint" id="inf-detail">加载中…</div>
    <div style="display:flex;gap:8px;margin-top:8px">
      <button class="btn primary" id="inf-btn-mock" onclick="setInference('mock')">启用模拟推理服务</button>
      <button class="btn ghost" id="inf-btn-real" onclick="setInference('real')">恢复真实推理</button>
    </div>
    <div class="apply-bar" id="inf-bar" style="display:none">
      <div class="spin"></div><span id="inf-txt">切换中…</span>
      <pre id="inf-log" class="log"></pre>
    </div>
  </section>
</div>

<!-- ============ 弹窗：端点 ============ -->
<div class="mask" id="m-ep" style="display:none">
  <div class="modal">
    <h3 id="ep-title">登记模型端点</h3>
    <div class="fm">
      <label>名称<input id="ep-name" placeholder="如 your-model-name"></label>
      <label>模型标识<input id="ep-model" placeholder="如 your-model-name"></label>
      <label>API 地址<input id="ep-base" placeholder="如 http://192.0.2.50:8001/v1"></label>
      <label>API Key<input id="ep-key" type="password" placeholder="编辑时留空表示保持原密钥"></label>
      <label>超时(秒)<input id="ep-timeout" type="number" value="120"></label>
      <label>备注<input id="ep-note" placeholder="选填"></label>
    </div>
    <div class="fm-act">
      <button class="btn ghost" onclick="closeM('m-ep')">取消</button>
      <button class="btn" onclick="probeEp()">连通性自检</button>
      <button class="btn primary" onclick="saveEp()">保存</button>
    </div>
    <pre id="ep-probe" class="log" style="display:none"></pre>
  </div>
</div>

<!-- ============ 弹窗：技能 ============ -->
<div class="mask" id="m-sk" style="display:none">
  <div class="modal wide">
    <h3 id="sk-title">新建技能</h3>
    <div class="fm">
      <label>名称<input id="sk-name" placeholder="如 remote-ops"></label>
      <label>描述（用于语义检索匹配用户提问）<input id="sk-desc" placeholder="当用户要求……时使用"></label>
      <label>正文 SKILL.md<textarea id="sk-body" rows="12" placeholder="## 步骤&#10;1. ..."></textarea></label>
    </div>
    <div class="fm-act">
      <button class="btn ghost" onclick="closeM('m-sk')">取消</button>
      <button class="btn primary" onclick="saveSkill()">保存并重建向量</button>
    </div>
  </div>
</div>

<!-- ============ 弹窗：主机 ============ -->
<div class="mask" id="m-hs" style="display:none">
  <div class="modal">
    <h3 id="hs-title">登记主机</h3>
    <div class="fm">
      <label>名称<input id="hs-name" placeholder="如 orch-01"></label>
      <label>主机地址<input id="hs-host" placeholder="如 192.0.2.10"></label>
      <label>端口<input id="hs-port" type="number" value="22"></label>
      <label>账号<input id="hs-user" placeholder="如 root"></label>
      <label>密码<input id="hs-pwd" type="password" placeholder="编辑时留空表示保持原密码"></label>
      <label>备注<input id="hs-note" placeholder="选填"></label>
    </div>
    <div class="fm-act">
      <button class="btn ghost" onclick="closeM('m-hs')">取消</button>
      <button class="btn primary" onclick="saveHost()">保存</button>
    </div>
  </div>
</div>

<style>
.wrap{max-width:1180px;margin:0 auto;padding:22px 20px 60px}
.hd h1{font-size:22px;margin:0 0 6px;color:#1a3a5c}
.hd .sub{margin:0 0 18px;color:#5a6b7d;font-size:13px;line-height:1.7}
.card{background:#fff;border:1px solid #e3e9f0;border-radius:10px;margin-bottom:18px;box-shadow:0 1px 3px rgba(30,90,168,.06)}
.card-hd{display:flex;align-items:center;justify-content:space-between;padding:14px 18px;border-bottom:1px solid #eef2f7;flex-wrap:wrap;gap:10px}
.card-hd h2{font-size:16px;margin:0;color:#1e5aa8}
.hd-right{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.pill{background:#eef4fb;color:#3c6ca8;border:1px solid #dbe7f5;border-radius:20px;padding:3px 10px;font-size:12px}
.hint{padding:8px 18px;color:#6b7c8f;font-size:12px;border-bottom:1px solid #f2f5f9}
.tbl{width:100%;border-collapse:collapse;font-size:13px}
.tbl th{background:#f7fafd;color:#4a5c70;font-weight:600;text-align:left;padding:9px 12px;border-bottom:1px solid #e8eef5;white-space:nowrap}
.tbl td{padding:9px 12px;border-bottom:1px solid #f2f5f9;vertical-align:top}
.tbl tr:hover td{background:#fbfdff}
.ta-c{text-align:center;white-space:nowrap}
.badge{white-space:nowrap}
.empty{color:#9aa8b8;text-align:center;padding:22px}
.mono{font-family:Consolas,Monaco,monospace;font-size:12px}
.muted{color:#8a99a8}
.btn{border:1px solid #1e5aa8;background:#1e5aa8;color:#fff;border-radius:6px;padding:5px 12px;font-size:13px;cursor:pointer}
.btn:hover{filter:brightness(1.08)}
.btn.ghost{background:#fff;color:#1e5aa8}
.btn.danger{background:#fff;color:#c0392b;border-color:#e3b8b2}
.btn.mini{padding:2px 8px;font-size:12px;margin:0 3px}
.badge{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px}
.badge.on{background:#e8f5ee;color:#226b43}
.badge.off{background:#f0f2f5;color:#77869a}
.badge.def{background:#eaf1fa;color:#1e5aa8}
.badge.warn{background:#fdf1e3;color:#a35a12}
.apply-bar{display:flex;align-items:center;gap:10px;padding:10px 18px;background:#f6faff;border-top:1px solid #e8eef5;flex-wrap:wrap}
.spin{width:14px;height:14px;border:2px solid #cfe0f3;border-top-color:#1e5aa8;border-radius:50%;animation:sp 1s linear infinite}
@keyframes sp{to{transform:rotate(360deg)}}
.log{flex:1;min-width:240px;max-height:120px;overflow:auto;background:#0e1b2a;color:#cfe3ff;border-radius:6px;padding:8px 10px;font-size:12px;margin:0;white-space:pre-wrap}
.mask{position:fixed;inset:0;background:rgba(16,32,52,.42);display:flex;align-items:center;justify-content:center;z-index:99}
.modal{background:#fff;border-radius:10px;width:520px;max-width:94vw;padding:20px 22px;box-shadow:0 12px 40px rgba(0,0,0,.2)}
.modal.wide{width:720px}
.modal h3{margin:0 0 14px;font-size:16px;color:#1a3a5c}
.fm label{display:block;margin-bottom:11px;font-size:13px;color:#41546b}
.fm input,.fm textarea{width:100%;margin-top:4px;padding:7px 10px;border:1px solid #cdd8e4;border-radius:6px;font-size:13px;font-family:inherit}
.fm textarea{font-family:Consolas,Monaco,monospace;font-size:12.5px;line-height:1.6}
.fm-act{display:flex;justify-content:flex-end;gap:8px;margin-top:14px}
.toast{position:fixed;right:20px;bottom:20px;background:#1a3a5c;color:#fff;padding:10px 16px;border-radius:8px;font-size:13px;z-index:200;display:none}
</style>

<script>
async function loadInference(){
  const r = await api('/api/settings/inference');
  if(!r.ok) return toast(r.error || '加载失败', true);
  const pill = document.getElementById('inf-pill');
  pill.textContent = r.mode === 'mock' ? '模拟推理启用中' : '真实推理（默认）';
  pill.style.cssText = r.mode === 'mock' ? 'background:#b45309;color:#fff' : '';
  const mh = r.mock_health || {};
  document.getElementById('inf-detail').textContent =
    '网关指向: ' + (r.yaml_base || '未知') + (r.consistent ? '' : '  [注意] conf 与网关实际指向不一致') +
    ' | mock 服务: ' + (mh.ok ? ('健康, fixtures=' + mh.fixtures + ', hits=' + mh.hits + ', miss=' + mh.miss) : '不可达');
  document.getElementById('inf-btn-mock').disabled = (r.mode === 'mock');
  document.getElementById('inf-btn-real').disabled = (r.mode === 'real');
}
async function setInference(mode){
  const label = mode === 'mock' ? '启用「模拟推理服务」' : '恢复「真实推理」';
  const extra = mode === 'mock' ? '切换后对话走 fixture 回放，仅用于回环测试。' : '';
  if(!confirm(label + '？网关将重启约 40-60 秒，期间对话不可用。' + extra)) return;
  const r = await api('/api/settings/inference/set', {mode: mode, confirm: true});
  if(!r.ok) return toast(r.error, true);
  pollInf();
}
async function pollInf(){
  const bar = document.getElementById('inf-bar');
  bar.style.display = '';
  const t = setInterval(async () => {
    const s = await api('/api/settings/apply/state');
    const mine = (s.name || '').startsWith('inference');
    document.getElementById('inf-txt').textContent = mine ? '切换中…' : '等待其他生效任务完成…';
    document.getElementById('inf-log').textContent = (s.log || []).join('\n');
    if(mine && (s.status === 'done' || s.status === 'failed')){
      clearInterval(t);
      bar.style.display = 'none';
      toast(s.status === 'done' ? '推理模式切换完成' : '切换失败，详见日志', s.status !== 'done');
      loadInference();
    }
  }, 2000);
}

const $ = id => document.getElementById(id);
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
function toast(msg,bad){const t=document.createElement('div');t.className='toast';t.textContent=msg;
  t.style.background=bad?'#c0392b':'#1a3a5c';document.body.appendChild(t);t.style.display='block';
  setTimeout(()=>{t.style.display='none';setTimeout(()=>t.remove(),300);},2600);}
async function api(path, body){
  const r = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'},
                                body: JSON.stringify(body||{})});
  return await r.json();
}
function openM(id){$(id).style.display='flex';} function closeM(id){$(id).style.display='none';}

/* ---------- 模型接入 ---------- */
let EPS = [];
async function loadModels(){
  const [m, gw] = await Promise.all([api('/api/settings/models'), api('/api/settings/gateway')]);
  if(!m.ok){ $('ep-tbody').innerHTML='<tr><td colspan="6" class="empty">'+esc(m.error)+'</td></tr>'; return; }
  EPS = m.rows || [];
  $('gw-st').textContent = '网关 ' + (gw.service||'?') + (gw.gateway?' · 就绪':' · 未就绪') + ' · 指向 ' + (gw.model||'?');
  $('gw-st').className = 'pill' + (gw.gateway?'':' badge-warn');
  $('litellm-now').innerHTML = '当前 litellm 实际指向：<code class="mono">' + esc(gw.model||'?') + '</code>' +
      (m.litellm_model? '' : '（配置缺失）') + '　·　别名 <code class="mono">agent-main</code> 固定，切换后端模型无需改编排器';
  const tb = $('ep-tbody'); tb.innerHTML = '';
  if(!EPS.length){ tb.innerHTML = '<tr><td colspan="6" class="empty">尚未登记端点——点右上「＋ 登记端点」接入后端模型 API</td></tr>'; return; }
  EPS.forEach(e => {
    const tr = document.createElement('tr');
    tr.innerHTML = '<td><b>'+esc(e.name)+'</b></td>'+
      '<td class="mono">'+esc(e.model)+'</td>'+
      '<td class="mono">'+esc(e.api_base)+'</td>'+
      '<td class="mono muted">'+esc(e.api_key_masked||'（未设）')+'</td>'+
      '<td>'+(e.is_default?'<span class="badge def">默认</span> ':'')+
          '<span class="badge '+(e.enabled?'on':'off')+'">'+(e.enabled?'启用':'停用')+'</span></td>'+
      '<td class="ta-c">'+
        (e.is_default? '' : '<button class="btn mini" onclick="setDef(\''+esc(e.name)+'\')">设为默认</button>')+
        '<button class="btn mini" onclick="probeEp(\''+esc(e.name)+'\')">自检</button>'+
        '<button class="btn mini" onclick="openEp(\''+esc(e.name)+'\')">编辑</button>'+
        '<button class="btn mini danger" onclick="delEp(\''+esc(e.name)+'\')">删除</button>'+
      '</td>';
    tb.appendChild(tr);
  });
}
function openEp(name){
  $('ep-title').textContent = name ? '编辑端点：'+name : '登记模型端点';
  const e = EPS.find(x => x.name===name) || {};
  $('ep-name').value = e.name||''; $('ep-model').value = e.model||'';
  $('ep-base').value = e.api_base||''; $('ep-key').value = '';
  $('ep-timeout').value = e.timeout||120; $('ep-note').value = e.note||'';
  $('ep-probe').style.display='none';
  openM('m-ep');
}
function epForm(){
  return {name:$('ep-name').value.trim(), model:$('ep-model').value.trim(), api_base:$('ep-base').value.trim(),
          api_key:$('ep-key').value, timeout:$('ep-timeout').value, note:$('ep-note').value.trim()};
}
async function saveEp(){
  const r = await api('/api/settings/models/save', epForm());
  if(!r.ok) return toast(r.error||'保存失败', true);
  closeM('m-ep'); toast('已保存：'+r.name);
  await loadModels();
  if(confirm('保存完成。是否立即设为默认并热生效到网关？\n（重启网关约 35-40 秒，期间对话会短暂不可用）')) applyNow(r.name);
}
async function probeEp(name){
  if(!name){ const f = epForm(); if(!f.name) return toast('先填名称', true);
             const r0 = await api('/api/settings/models/save', f); if(!r0.ok) return toast(r0.error, true);
             name = r0.name; await loadModels(); }
  const box = $('ep-probe'); box.style.display='block'; box.textContent='自检中…（探 /v1/models + 一次真实补全）';
  const r = await api('/api/settings/models/probe', {name});
  let t = '模型列表：' + (r.models_ok? 'PASS（'+(r.model_ids||[]).join(', ')+'）' : 'FAIL '+(r.models_error||'')) + '\n';
  t += '对话补全：' + (r.chat_ok? 'PASS（尾字：'+(r.chat_tail||'')+'）' : (r.chat_error||'未执行'));
  box.textContent = t;
  toast(r.models_ok && r.chat_ok ? '自检通过' : '自检未通过', !(r.models_ok && r.chat_ok));
}
async function setDef(name){ const r = await api('/api/settings/models/default', {name});
  if(!r.ok) return toast(r.error, true); toast('已设为默认：'+name+'（点「应用生效」下发到网关）'); loadModels(); }
function confirmApply(){
  const d = EPS.find(x => x.is_default);
  const t = d ? ('将把「'+d.name+'（'+d.model+'）」下发到网关并重启 LiteLLM（约 35-40 秒，期间对话短暂不可用）。继续？')
              : '警告：当前没有「默认且启用」的端点，应用会失败。仍要尝试吗？';
  if(confirm(t)) applyNow('');
}
async function delEp(name){ if(!confirm('删除端点 '+name+'？')) return;
  const r = await api('/api/settings/models/delete', {name}); if(!r.ok) return toast(r.error, true);
  toast('已删除'); loadModels(); }
async function applyNow(name){
  $('apply-bar').style.display='flex'; $('apply-log').textContent='';
  const r = await api('/api/settings/apply', {name});
  if(!r.ok){ $('apply-bar').style.display='none'; return toast(r.error, true); }
  pollApply();
}
async function pollApply(){
  const s = await api('/api/settings/apply/state');
  $('apply-log').textContent = (s.log||[]).join('\n');
  $('apply-txt').textContent = s.status==='running' ? '应用中…' : (s.status==='done'?'生效完成':'生效失败');
  if(s.status==='running'){ setTimeout(pollApply, 2000); return; }
  $('apply-bar').style.display='none';
  toast(s.status==='done' ? '网关已生效' : '生效失败，详见日志', s.status!=='done');
  loadModels();
}

/* ---------- 用户管理（v3.7） ---------- */
async function loadUsers(){
  const r = await api('/api/users/list');
  const tb = document.getElementById('us-tbody');
  if(!tb) return;
  if(!r.ok){ tb.innerHTML = '<tr><td colspan="5" class="empty">'+esc(r.error||'加载失败')+'</td></tr>'; return; }
  const rows = r.rows || [];
  if(!rows.length){ tb.innerHTML = '<tr><td colspan="5" class="empty">无用户</td></tr>'; return; }
  tb.innerHTML = rows.map(u =>
    '<tr><td>'+u.id+'</td><td><b>'+esc(u.username)+'</b></td><td>'+esc(u.role)+'</td>'
    +'<td style="color:#6b7280">'+esc(String(u.created_at||'').slice(0,19))+'</td>'
    +'<td class="ta-c"><button class="btn mini" data-user="'+esc(u.username)+'">重置密码</button></td></tr>'
  ).join('');
  tb.querySelectorAll('button[data-user]').forEach(function(b){
    b.addEventListener('click', function(){ resetPw(b.getAttribute('data-user')); });
  });
}
async function createUser(){
  const u = document.getElementById('us-name').value.trim();
  const p = document.getElementById('us-pw').value;
  const role = document.getElementById('us-role').value;
  if(!u || !p) return toast('用户名与密码必填', true);
  const r = await api('/api/users/create', {username:u, password:p, role:role});
  if(!r.ok) return toast(r.error||'创建失败', true);
  toast('已创建：'+u);
  document.getElementById('us-name').value=''; document.getElementById('us-pw').value='';
  loadUsers();
}
async function resetPw(username){
  const p = prompt('为 '+username+' 设置新密码（≥6 位）：');
  if(!p) return;
  const r = await api('/api/users/resetpw', {username:username, password:p});
  if(!r.ok) return toast(r.error||'重置失败', true);
  toast('密码已重置（该用户所有会话已失效）');
}

/* ========== 列表分页组件（本页独立 script 作用域） ========== */
const SKPG={page:1,size:20};
function renderSkPager(total,onGo){
  const pages=Math.max(1,Math.ceil(total/SKPG.size));
  if(SKPG.page>pages)SKPG.page=pages; if(SKPG.page<1)SKPG.page=1;
  const from=total?(SKPG.page-1)*SKPG.size+1:0,to=Math.min(total,SKPG.page*SKPG.size);
  let b="";
  const mk=(p,l,d,c)=>'<button data-skpg="'+p+'" '+(d?'disabled':'')+' class="'+(c?'pg-cur':'')+'">'+l+'</button>';
  b+=mk(SKPG.page-1,"‹ 上一页",SKPG.page<=1,false);
  const win=[];
  for(let p=1;p<=pages;p++){ if(p===1||p===pages||Math.abs(p-SKPG.page)<=2) win.push(p); }
  let last=0;
  for(const p of win){ if(last&&p-last>1)b+='<span class="pg-gap">…</span>'; b+=mk(p,String(p),false,p===SKPG.page); last=p; }
  b+=mk(SKPG.page+1,"下一页 ›",SKPG.page>=pages,false);
  const el=document.getElementById('sk-pager');
  if(!el)return;
  el.className='pager';
  el.innerHTML='<span class="pg-info">共 '+total+' 条技能</span><span>第 '+from+'-'+to+' 条</span>'+
    '<span style="margin-left:auto">每页<select data-sksize>'+
    [10,20,50,100].map(n=>'<option value="'+n+'" '+(n===SKPG.size?'selected':'')+'>'+n+'</option>').join("")+
    '</select> 条</span>'+b;
  el.querySelectorAll('button[data-skpg]').forEach(x=>{
    x.onclick=()=>{ SKPG.page=Number(x.dataset.skpg); onGo(); };
  });
  const sel=el.querySelector('select[data-sksize]');
  if(sel) sel.onchange=()=>{ SKPG.size=Number(sel.value); SKPG.page=1; onGo(); };
}
/* ========== end 分页组件 ========== */

async function loadSkills(){
  const r = await api('/api/settings/skills');
  if(!r.ok){ $('sk-tbody').innerHTML='<tr><td colspan="6" class="empty">'+esc(r.error)+'</td></tr>'; return; }
  const rows = r.rows||[]; const tb = $('sk-tbody'); tb.innerHTML='';
  if(!rows.length){ tb.innerHTML='<tr><td colspan="6" class="empty">暂无技能</td></tr>';
    const pe=document.getElementById('sk-pager'); if(pe)pe.innerHTML=''; return; }
  // 分页：渲染页码条 + 只渲染当前页切片
  renderSkPager(rows.length, loadSkills);
  const pages=Math.max(1,Math.ceil(rows.length/SKPG.size));
  if(SKPG.page>pages)SKPG.page=pages; if(SKPG.page<1)SKPG.page=1;
  rows.slice((SKPG.page-1)*SKPG.size, SKPG.page*SKPG.size).forEach(s => {
    const tr = document.createElement('tr');
    tr.innerHTML = '<td><b>'+esc(s.name)+'</b></td>'+
      '<td>'+esc(s.description)+'</td>'+
      '<td class="muted">'+esc(s.body_head||'')+'…（'+(s.body_len||0)+' 字）</td>'+
      '<td>'+(s.embedded? '<span class="badge on">已向量化</span>' : '<span class="badge warn">待重建</span>')+'</td>'+
      '<td><span class="badge '+(s.enabled?'on':'off')+'">'+(s.enabled?'启用':'停用')+'</span></td>'+
      '<td class="ta-c">'+
        '<button class="btn mini" onclick="tgSkill(\''+esc(s.name)+'\','+(s.enabled?'false':'true')+')">'+(s.enabled?'停用':'启用')+'</button>'+
        '<button class="btn mini" onclick="openSkill(\''+esc(s.name)+'\')">编辑</button>'+
        '<button class="btn mini" onclick="reEmb(\''+esc(s.name)+'\')">重建向量</button>'+
        '<button class="btn mini danger" onclick="delSkill(\''+esc(s.name)+'\')">删除</button>'+
      '</td>';
    tb.appendChild(tr);
  });
}
async function openSkill(name){
  $('sk-title').textContent = name ? '编辑技能：'+name : '新建技能';
  $('sk-name').value = name||''; $('sk-desc').value=''; $('sk-body').value='';
  if(name){ const r = await api('/api/settings/skills/get', {name});
            if(r.ok && r.skill){ $('sk-desc').value = r.skill.description||''; $('sk-body').value = r.skill.body||''; } }
  openM('m-sk');
}
async function saveSkill(){
  const r = await api('/api/settings/skills/save', {name:$('sk-name').value.trim(),
      description:$('sk-desc').value.trim(), body:$('sk-body').value});
  if(!r.ok) return toast(r.error, true);
  closeM('m-sk'); toast('已保存并重建向量'); loadSkills();
}
async function delSkill(n){ if(!confirm('删除技能 '+n+'？')) return;
  const r = await api('/api/settings/skills/delete', {name:n}); if(!r.ok) return toast(r.error, true); toast('已删除'); loadSkills(); }
async function tgSkill(n,en){ const r = await api('/api/settings/skills/toggle', {name:n, enabled:en});
  if(!r.ok) return toast(r.error, true); loadSkills(); }
async function reEmb(n){ const r = await api('/api/settings/skills/embed', {name:n});
  if(!r.ok) return toast(r.error, true); toast('向量已重建'); loadSkills(); }

/* ---------- 主机 ---------- */
async function loadHosts(){
  const r = await api('/api/settings/hosts');
  if(!r.ok){ $('hs-tbody').innerHTML='<tr><td colspan="7" class="empty">'+esc(r.error)+'</td></tr>'; return; }
  const rows = r.rows||[]; const tb = $('hs-tbody'); tb.innerHTML='';
  if(!rows.length){ tb.innerHTML='<tr><td colspan="7" class="empty">暂无登记主机</td></tr>'; return; }
  rows.forEach(h => {
    const tr = document.createElement('tr');
    tr.innerHTML = '<td><b>'+esc(h.name)+'</b></td><td class="mono">'+esc(h.host)+':'+esc(h.port)+'</td>'+
      '<td>'+esc(h.port)+'</td><td>'+esc(h.username)+'</td>'+
      '<td class="mono muted">'+esc(h.password_masked||'（未设）')+'</td><td class="muted">'+esc(h.note||'')+'</td>'+
      '<td class="ta-c"><button class="btn mini" onclick="openHost(\''+esc(h.name)+'\')">编辑</button>'+
      '<button class="btn mini danger" onclick="delHost(\''+esc(h.name)+'\')">删除</button></td>';
    tb.appendChild(tr);
  });
}
let HOSTS = [];
async function openHost(name){
  $('hs-title').textContent = name ? '编辑主机：'+name : '登记主机';
  if(!HOSTS.length){ const r = await api('/api/settings/hosts'); HOSTS = (r.rows||[]); }
  const h = HOSTS.find(x => x.name===name) || {};
  $('hs-name').value=h.name||''; $('hs-host').value=h.host||''; $('hs-port').value=h.port||22;
  $('hs-user').value=h.username||''; $('hs-pwd').value=''; $('hs-note').value=h.note||'';
  openM('m-hs');
}
async function saveHost(){
  const r = await api('/api/settings/hosts/save', {name:$('hs-name').value.trim(), host:$('hs-host').value.trim(),
      port:$('hs-port').value, username:$('hs-user').value.trim(), password:$('hs-pwd').value, note:$('hs-note').value.trim()});
  if(!r.ok) return toast(r.error, true);
  closeM('m-hs'); HOSTS=[]; toast('已保存：'+r.name); loadHosts();
}
async function delHost(n){ if(!confirm('删除主机 '+n+'？')) return;
  const r = await api('/api/settings/hosts/delete', {name:n}); if(!r.ok) return toast(r.error, true); HOSTS=[]; toast('已删除'); loadHosts(); }

/* ---------- 启动 ---------- */
loadModels(); loadSkills(); loadHosts(); loadUsers();
</script>"""

# v3.8：技能管理 / 用户管理拆分为独立二级菜单页

SKILLS_BODY = SETTINGS_BODY
USERS_BODY = SETTINGS_BODY
SKILLS_BODY = SETTINGS_BODY
USERS_BODY = SETTINGS_BODY
SKILLS_BODY = SETTINGS_BODY
USERS_BODY = SETTINGS_BODY
SKILLS_BODY = SETTINGS_BODY
USERS_BODY = SETTINGS_BODY
SKILLS_BODY = SETTINGS_BODY
USERS_BODY = SETTINGS_BODY
SKILLS_BODY = SETTINGS_BODY
USERS_BODY = SETTINGS_BODY
SKILLS_HTML = _page_shell("系统配置 · 技能管理", "skills",
    SKILLS_BODY.replace("<script>", "<style>#sec-model,#sec-users,#sec-hosts,#sec-infer,#sec-portal,#sec-orch{display:none}</style><script>", 1))
USERS_HTML = _page_shell("系统配置 · 用户管理", "users",
    USERS_BODY.replace("<script>", "<style>#sec-model,#sec-skills,#sec-hosts,#sec-infer,#sec-portal,#sec-orch{display:none}</style><script>", 1))
SETTINGS_HTML = _topo_replace(_page_shell("系统配置", "settings", SETTINGS_BODY)).replace("<script>", "<style>#sec-skills,#sec-users{display:none}</style><script>", 1)
PAGE_HTML = _topo_replace(_page_shell("总览", "home", HOME_BODY))
SCALE_BODY = r'''
<div class="wrap">
  <div class="pagehead"><h2>部署与运维 · 集群伸缩</h2>
    <span class="sub">在线增删沙箱节点（不影响部署状态，与部署/重置流程分离）；部署与重置请回「部署与运维」页走向导</span>
  </div>
  <div class="panel" style="border-left:3px solid var(--blue)">
    <h3>集群伸缩 <span class="badge ok">在线操作 · 不影响部署状态</span></h3>
    <p class="mut" style="margin:6px 0 10px;line-height:1.8">扩容/缩容只增删<strong>沙箱节点</strong>，不触碰已部署组件与门户；部署进行中不可伸缩（任务互斥）。加入需控制节点到新节点已 SSH 互信；缩容有末位禁缩与两次确认护栏。</p>
    <table style="width:100%;border-collapse:collapse;font-size:13px">
      <thead><tr style="background:#f0f5fb"><th style="padding:6px;border:1px solid #e3ebf5">节点</th><th style="border:1px solid #e3ebf5">IP</th><th style="border:1px solid #e3ebf5">角色</th><th style="border:1px solid #e3ebf5">bridge</th><th style="border:1px solid #e3ebf5">操作</th></tr></thead>
      <tbody id="scNodes"><tr><td colspan="5" style="padding:8px;color:#68789b">加载中…</td></tr></tbody>
    </table>
    <div style="margin-top:10px;display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end">
      <label>新节点 IP <input id="scIp" size="14" placeholder="192.0.2.x"></label>
      <label>节点名 <input id="scName" size="14" placeholder="留空自动命名"></label>
      <button class="btn" onclick="scOut()">加入集群（八步）</button>
      <button class="btn" onclick="loadScale()">刷新</button>
    </div>
    <div style="margin-top:8px"><span id="scJob" style="font-size:13px"></span></div>
    <div id="scLog" role="log" style="white-space:pre-wrap;font-family:Consolas,monospace;background:#fff;border:1px solid #d9e2ec;color:#1b2a4a;padding:10px;max-height:220px;overflow:auto;font-size:12px;margin-top:8px">（伸缩任务日志）</div>
  </div>
  <script>
  let _scTimer = null;
  async function loadScale(){
    try{
      const d = await (await fetch("/api/scale/state")).json();
      const tb = document.getElementById("scNodes");
      if(!d.ok){ tb.innerHTML = '<tr><td colspan="5" style="padding:8px;color:#b33">向导服务未响应: '+(d.error||"")+'</td></tr>'; return; }
      tb.innerHTML = "";
      const bmap = {}; (d.bridges||[]).forEach(b => bmap[b.ip] = b.ok);
      (d.nodes||[]).forEach(n => {
        const isSbx = n.role === "sandbox";
        const tr = document.createElement("tr");
        tr.innerHTML = `<td style="padding:5px;border:1px solid #e3ebf5">${n.name}</td><td style="border:1px solid #e3ebf5">${n.ip}</td>`+
          `<td style="border:1px solid #e3ebf5">${({orch:"编排",data:"数据",sandbox:"沙箱",obs:"观测"}[n.role])||n.role}</td>`+
          `<td style="border:1px solid #e3ebf5">${isSbx ? (bmap[n.ip] ? "✅ 健康" : "❌ 不通") : "—"}</td>`+
          `<td style="border:1px solid #e3ebf5">${isSbx ? `<button class="btn" onclick="scIn('${n.ip}','${n.name}')">移出集群</button>` : "—"}</td>`;
        tb.appendChild(tr);
      });
    }catch(e){ console.error(e); }
  }
  async function scOut(){
    const ip = document.getElementById("scIp").value.trim();
    if(!ip) return alert("填新节点 IP");
    if(!confirm("向集群加入沙箱节点 "+ip+"（八步流水线，约 3-6 分钟）？")) return;
    const r = await (await fetch("/api/scale/out", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({ip: ip, name: document.getElementById("scName").value.trim()})})).json();
    if(!r.ok) return alert("失败: "+(r.error||""));
    scPoll();
  }
  async function scIn(ip, name){
    if(!confirm("确认把 "+name+"（"+ip+"）移出集群？其池容器将销毁、任务不再分发到该节点。")) return;
    if(!confirm("再次确认：可用「加入集群」重新加回。继续？")) return;
    const r = await (await fetch("/api/scale/in", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({ip: ip, name: name, confirm: "yes"})})).json();
    if(!r.ok) return alert("失败: "+(r.error||""));
    scPoll();
  }
  async function scPoll(){
    if(_scTimer) clearInterval(_scTimer);
    _scTimer = setInterval(async () => {
      const lg = await (await fetch("/api/scale/log")).json();
      document.getElementById("scLog").textContent = (lg.ok && lg.tail) ? lg.tail : "（暂无日志）";
      const m = (lg.tail||"").match(/runner done rc=(-?\d+)/);
      if(m){ clearInterval(_scTimer); _scTimer = null; loadScale(); }
    }, 2000);
  }
  loadScale();
  </script>
</div>
'''
SCALE_HTML = _page_shell("部署与运维 · 集群伸缩", "scale", SCALE_BODY)

OPS_HTML = _topo_replace(_page_shell("部署与运维", "ops", OPS_BODY))
CONSOLE_HTML = _page_shell(
    "智能对话", "console",
    CONSOLE_BODY.replace("__KBDJS__", _KBD_JS_OK if KB_OK else _KBD_JS_NO))

# ---- 观测分析页（T3：Langfuse/Grafana/Prometheus/Locust/LiteLLM 聚合；
#      控制台已升一级导航，不再重复出现） ----
_obs_cards = []
for _l in ROLE_LINKS:
    if _l["name"] == "Agent 控制台":
        continue
    _obs_cards.append(
        '<a class="lnk" href="%s" target="_blank"><b>%s</b><p>%s</p>'
        '<span class="go">%s ↗</span></a>'
        % (_l["url"], _esc(_l["name"]), _esc(_l["desc"]), _esc(_l.get("go", "打开"))))
OBS_HTML = _page_shell("观测分析", "obs", r"""
<div class="wrap">
  <div class="pagehead"><h2>观测分析</h2>
    <span class="sub">节点与容器资源、调用指标页内直读；深挖细节仍可走快捷入口（SSO 免登录）</span></div>
  <div class="grid links">__CARDS__</div>
  <div class="hint">Langfuse / LiteLLM 经 SSO 代填免登录；Grafana 经 auth.proxy 代理认证免登录；各入口实时健康状态见总览"服务健康状态"。</div>
<div class="panel" style="margin-top:14px">
  <h3>沙箱容器 → 用户 <span class="mut" style="font-size:12px;font-weight:400">多用户实测时每个 loadtest 用户一个专属容器</span></h3>
  <div id="obsSbx" style="font-size:13px">加载中…</div>
</div>
<div class="panel" style="margin-top:14px">
  <h3>节点资源（最近 6 小时 · 全部节点）</h3>
  <p class="mut" style="margin:4px 0 8px">CPU 利用率 / 内存使用率（node_exporter，Prometheus 聚合）</p>
  <div id="obsCpu"></div><div id="obsCpuLegend" class="legend" style="margin:2px 0 10px"></div>
  <div id="obsMem"></div><div id="obsMemLegend" class="legend"></div>
</div>
<div class="panel" style="margin-top:14px">
  <h3>容器资源（最近 6 小时 · 每节点均值）</h3>
  <p class="mut" style="margin:4px 0 8px">按容器聚合的 CPU 利用率（%单核）与内存（MB），Top 序列（cAdvisor）</p>
  <div id="obsCCpu"></div><div id="obsCCpuLegend" class="legend" style="margin:2px 0 10px"></div>
  <div id="obsCMem"></div><div id="obsCMemLegend" class="legend"></div>
</div>
<div class="grid" style="margin-top:14px;grid-template-columns:1fr 1fr">
  <div class="panel">
    <h3>LiteLLM 调用指标 <span class="badge ok" id="ltBadge">加载中</span></h3>
    <div id="ltKpi" class="mut" style="margin:6px 0 4px;font-size:13px">—</div>
    <div id="ltChart"></div><div id="ltLegend" class="legend"></div>
    <div id="ltModels" style="margin-top:8px;font-size:12.5px;color:#3d4f76"></div>
  </div>
  <div class="panel">
    <h3>Langfuse 调用指标 <span class="badge ok" id="lfBadge">加载中</span></h3>
    <div id="lfKpi" class="mut" style="margin:6px 0 4px;font-size:13px">—</div>
    <div id="lfChart"></div><div id="lfLegend" class="legend"></div>
  </div>
</div>
<script>
const OBS_COLORS = ["#1d4ed8","#12b76a","#f4a100","#9b5cf6","#e5484d","#0ea5e9","#d6409f","#6b7280"];
function fmtT(t){ const d=new Date(t*1000); return ("0"+d.getHours()).slice(-2)+":"+("0"+d.getMinutes()).slice(-2); }
function obsChart(elId, lgId, series, unit, ts){
  ts = ts || [];
  const W=1200,H=230,P={l:46,r:14,t:12,b:30};
  let s=""; let keys=Object.keys(series);
  const gid="g"+Math.abs((elId+keys.join("")).split("").reduce((a,c)=>a+c.charCodeAt(0),0));
  const n=Math.max(...keys.map(k=>series[k].length),1);
  const vmax=Math.max(...keys.map(k=>Math.max(...series[k])),0);
  const nice=[1,2,5,10,20,25,50,100,200,500,1000,2000,5000];
  const top=Math.max(nice.find(v=>v>=vmax*1.08)??Math.ceil(vmax*1.08),1);
  const dec=top<=5?1:0;
  const x=i=>P.l+i*(W-P.l-P.r)/Math.max(n-1,1);
  const y=v=>P.t+(H-P.t-P.b)*(1-Math.min(Math.max(v,0),top)/top);
  s+=`<defs><linearGradient id="${gid}" x1="0" y1="0" x2="0" y2="1">`+
     `<stop offset="0" stop-color="#1d4ed8" stop-opacity=".14"/><stop offset="1" stop-color="#1d4ed8" stop-opacity="0"/></linearGradient>`+
     `<linearGradient id="${gid}b" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#f7faff"/><stop offset="1" stop-color="#eef3fa"/></linearGradient></defs>`;
  s+=`<rect x="${P.l}" y="${P.t}" width="${W-P.l-P.r}" height="${H-P.t-P.b}" fill="url(#${gid}b)" rx="6"/>`;
  for(let g=0;g<=4;g++){const v=top*g/4;
    s+=`<line x1="${P.l}" y1="${y(v)}" x2="${W-P.r}" y2="${y(v)}" stroke="${g===0?"#d5deeb":"#e7edf6"}" stroke-width="1"/>`+
       `<text x="${P.l-7}" y="${y(v)+4}" font-size="10" fill="#8fa3c8" text-anchor="end">${v.toFixed(dec)}</text>`;}
  if(ts.length>1){
    const ticks=[0,Math.floor(n/3),Math.floor(2*n/3),n-1];
    for(const ti of ticks){ if(ts[ti]===undefined)continue;
      s+=`<text x="${x(ti)}" y="${H-6}" font-size="10" fill="#8fa3c8" text-anchor="middle">${fmtT(ts[ti])}</text>`; }
  }
  keys.forEach((k,idx)=>{
    const arr=series[k]; if(!arr.length)return;
    const c=OBS_COLORS[idx%OBS_COLORS.length];
    const pts=arr.map((v,i)=>`${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(" ");
    if(idx===0){s+=`<polygon points="${P.l},${y(0)} ${pts} ${x(arr.length-1).toFixed(1)},${y(0)}" fill="url(#${gid})" stroke="none"/>`;}
    s+=`<polyline points="${pts}" fill="none" stroke="${c}" stroke-width="${idx===0?2.4:1.8}" stroke-linecap="round" stroke-linejoin="round"/>`;
  });
  s+=`<line id="hv-${elId}" x1="0" y1="${P.t}" x2="0" y2="${H-P.b}" stroke="#1d4ed8" stroke-width="1" stroke-dasharray="3 3" visibility="hidden"/>`;
  s+=`<rect x="${P.l}" y="${P.t}" width="${W-P.l-P.r}" height="${H-P.t-P.b}" fill="transparent" id="hvr-${elId}"/>`;
  document.getElementById(elId).innerHTML=`<div style="position:relative"><svg id="hvs-${elId}" viewBox="0 0 ${W} ${H}" style="width:100%;height:auto">${s}</svg>`+
    `<div id="hvt-${elId}" style="display:none;position:absolute;pointer-events:none;background:#fff;border:1px solid #d9e2ec;color:#1b2a4a;border-radius:8px;padding:8px 10px;font-size:12px;z-index:50;white-space:nowrap"></div></div>`;
  document.getElementById(lgId).innerHTML=keys.map((k,idx)=>`<span><i style="background:${OBS_COLORS[idx%OBS_COLORS.length]}"></i>${k}</span>`).join("");
  bindHover("hvs-"+elId, "hvr-"+elId, "hvt-"+elId, series, ts, x, y, keys, OBS_COLORS, W, H, P);
}
function topN(series, n){
  const arr = Object.entries(series).map(([k,v])=>[k, v.reduce((a,b)=>a+b,0)/Math.max(v.length,1)]);
  arr.sort((a,b)=>b[1]-a[1]);
  const keep = new Set(arr.slice(0,n).map(x=>x[0]));
  const out = {}; for(const k of Object.keys(series)) if(keep.has(k)) out[k]=series[k];
  return out;
}
function bindHover(svgId, rectId, tipId, series, ts, x, y, keys, palette, W, H, P){
  const svg=document.getElementById(svgId), rect=document.getElementById(rectId), tip=document.getElementById(tipId);
  if(!svg||!rect||!tip)return;
  const hv = svg.querySelector('line[id^="hv-"]');
  rect.addEventListener("mousemove",(ev)=>{
    const r=svg.getBoundingClientRect();
    const mx=(ev.clientX-r.left)*(W/r.width);
    const n=Math.max(...keys.map(k=>series[k].length),1);
    let i=Math.round((mx-P.l)/((W-P.l-P.r)/Math.max(n-1,1)));
    i=Math.max(0,Math.min(i,n-1));
    if(hv){hv.setAttribute("x1",x(i));hv.setAttribute("x2",x(i));hv.setAttribute("visibility","visible");}
    if(tip){
      let html = ts&&ts[i] ? "<b>"+fmtT(ts[i])+"</b><br>" : "";
      keys.forEach((k,idx)=>{ const v=series[k][i]; if(v===undefined)return;
        html+=`<span style="color:${palette[idx%palette.length]}">●</span> ${k}: <b>${v}</b><br>`; });
      tip.innerHTML=html; tip.style.display="block";
      const pv=svg.parentElement.getBoundingClientRect();
      let tx=(ev.clientX-pv.left)+14;
      if(tx+190>pv.width) tx=(ev.clientX-pv.left)-200;
      tip.style.left=tx+"px"; tip.style.top=(ev.clientY-pv.top-10)+"px";
    }
  });
  rect.addEventListener("mouseleave",()=>{ if(hv)hv.setAttribute("visibility","hidden"); if(tip)tip.style.display="none"; });
}
function topN(series, n){
  const arr = Object.entries(series).map(([k,v])=>[k, v.reduce((a,b)=>a+b,0)/Math.max(v.length,1)]);
  arr.sort((a,b)=>b[1]-a[1]);
  const keep = new Set(arr.slice(0,n).map(x=>x[0]));
  const out = {}; for(const k of Object.keys(series)) if(keep.has(k)) out[k]=series[k];
  return out;
}
async function loadObs(){
  try{
    const d=await (await fetch("/api/obs/series")).json();
    const T = d.ts_axis||[];
    const sb = d.sbx||[];
    document.getElementById("obsSbx").innerHTML = sb.length ?
      ("<table class=\"tbl\" style=\"width:100%;border-collapse:collapse\"><thead><tr>" +
       "<th style=\"text-align:left;padding:4px 8px;border-bottom:1px solid #e3ebf5\">节点</th>" +
       "<th style=\"text-align:left;padding:4px 8px;border-bottom:1px solid #e3ebf5\">容器</th>" +
       "<th style=\"text-align:left;padding:4px 8px;border-bottom:1px solid #e3ebf5\">用户</th>" +
       "<th style=\"text-align:left;padding:4px 8px;border-bottom:1px solid #e3ebf5\">状态</th></tr></thead><tbody>" +
       sb.map(x => "<tr><td style=\"padding:4px 8px\">" + x.node + "</td><td style=\"padding:4px 8px\"><code>" +
         x.container + "</code></td><td style=\"padding:4px 8px\"><b>" + x.user + "</b></td>" +
         "<td style=\"padding:4px 8px\">" + x.status + "</td></tr>").join("") + "</tbody></table>") :
      "当前无活跃用户沙箱容器（空闲已回收，或未在跑多用户任务）";
    obsChart("obsCpu","obsCpuLegend", d.node_cpu||{}, "%", T);
    obsChart("obsMem","obsMemLegend", d.node_mem||{}, "%", T);
    obsChart("obsCCpu","obsCCpuLegend", topN(d.cont_cpu||{}, 6), "%", T);
    obsChart("obsCMem","obsCMemLegend", topN(d.cont_mem||{}, 6), "MB", T);
  }catch(e){ console.error(e); }
  try{
    const d = await (await fetch("/api/obs/llm")).json();
    const bt = (id, ok, txt) => { const e = document.getElementById(id); e.className = "badge " + (ok ? "ok" : "bad"); e.textContent = txt; };
    if (d.litellm_ready) {
      bt("ltBadge", true, "24h 实时");
      const k = d.litellm_sum;
      document.getElementById("ltKpi").innerHTML = "调用 <b>"+k.calls+"</b> 次 · Token <b>"+k.tokens.toLocaleString()+"</b> · 花费 <b>$"+k.spend+"</b> · 平均延迟 <b>"+k.avg_ms+"ms</b>";
      obsChart("ltChart","ltLegend",
        { "\u8bf7\u6c42\u6570": d.litellm_hourly.map(x=>x.calls),
          "\u5e73\u5747\u5ef6\u8fdfms": d.litellm_hourly.map(x=>x.avg_ms) }, "");
      document.getElementById("ltModels").innerHTML = "<b>按模型：</b>" + d.litellm_models.map(m =>
        m.model+" ("+m.calls+" 次 / "+m.tokens.toLocaleString()+" tok / $"+m.spend+")").join(" · ");
    } else { bt("ltBadge", false, "数据不可用"); }
    if (d.lf_ready) {
      bt("lfBadge", true, "24h 实时");
      const k = d.lf_sum;
      document.getElementById("lfKpi").innerHTML = "生成调用 <b>"+k.calls+"</b> 次 · 平均延迟 <b>"+k.avg_ms+"ms</b> · 成本 <b>$"+k.cost+"</b>";
      obsChart("lfChart","lfLegend",
        { "\u8c03\u7528\u6570": d.lf_hourly.map(x=>x.calls),
          "\u5e73\u5747\u5ef6\u8fdfms": d.lf_hourly.map(x=>x.avg_ms) }, "");
    } else { bt("lfBadge", false, "数据不可用"); }
  }catch(e){ console.error(e); }
}
loadObs(); setInterval(loadObs, 60000);
</script></div>

""".replace("__CARDS__", "".join(_obs_cards)))

# ---- 部署向导探活（T3：/api/wiz 供总览环境徽标与部署运维页状态卡使用，15s 缓存；
#      向导保持独立服务不嵌入，见 T3 定案） ----
_WIZ = {"ts": 0.0, "data": None}




def _pg_pw_from_conf():
    """v4.35：PG 口令一律从 conf 的 *_dsn 现取，代码内不再保留任何静态口令。
    找不到返回空串，调用方退回 os.environ 里已有的 PGPASSWORD（如 systemd EnvironmentFile）。"""
    import configparser as _cp
    cp = _cp.ConfigParser()
    cp.optionxform = str
    try:
        cp.read("/etc/agentstack/agentstack.conf", encoding="utf-8")
    except Exception:
        return ""
    for sec in cp.sections():
        for k, v in cp[sec].items():
            if not k.lower().endswith("dsn") or "://" not in v:
                continue
            try:
                rest = v.split("://", 1)[1]
                cred = rest.rsplit("@", 1)[0]
                pw = cred.split(":", 1)[1]
            except Exception:
                continue
            if len(pw) >= 16:
                return pw
    return ""


def _obs_psql(sql):
    """数据节点的 litellm 库查询（LiteLLM_SpendLogs），返回行列表"""
    import subprocess as _sp
    env = dict(os.environ)
    _pw = _pg_pw_from_conf()
    if _pw:
        env["PGPASSWORD"] = _pw
    try:
        p = _sp.run(["psql", "-h", "192.0.2.11", "-U", "agent", "-d", "litellm",
                     "-A", "-F", "|", "-t", "-c", sql],
                    capture_output=True, text=True, timeout=15, env=env)
        rows = []
        for ln in p.stdout.splitlines():
            ln = ln.strip()
            if ln:
                rows.append(ln.split("|"))
        return rows
    except Exception:
        return []


def _obs_ch(sql):
    """a3 的 langfuse ClickHouse 查询（default 库），返回行列表（base64 通道免引号嵌套）"""
    try:
        import base64 as _b64
        b64 = _b64.b64encode(sql.encode()).decode()
        cmd = ("echo %s | base64 -d | docker exec -i langfuse-clickhouse-1 clickhouse-client" % b64)
        p = subprocess.run(["ssh", "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
                            "root@192.0.2.13", cmd],
                           capture_output=True, text=True, timeout=20)
        rows = []
        for ln in p.stdout.splitlines():
            ln = ln.strip()
            if ln:
                rows.append(ln.split("\t"))
        return rows
    except Exception:
        return []


def obs_llm_metrics():
    """LiteLLM（spend_logs）与 Langfuse（CH observations）24h 调用指标"""
    out = {"litellm_ready": False, "lf_ready": False}
    try:
        rows = _obs_psql('SELECT count(*), coalesce(sum("total_tokens"),0), '
                         'coalesce(round(sum("spend")::numeric,4),0), '
                         'coalesce(round(avg("request_duration_ms")),0) '
                         'FROM "LiteLLM_SpendLogs" WHERE "startTime" > now() - make_interval(hours => 24)')
        if rows and rows[0][0].isdigit():
            out["litellm_ready"] = True
            out["litellm_sum"] = {"calls": int(rows[0][0]), "tokens": int(float(rows[0][1])),
                                  "spend": float(rows[0][2]), "avg_ms": int(float(rows[0][3]))}
            cur = _obs_psql('SELECT to_char(date_trunc($$hour$$, "startTime"), $$MM-DD HH24:00$$) h, '
                            'count(*), coalesce(round(avg("request_duration_ms")),0), sum("total_tokens") '
                            'FROM "LiteLLM_SpendLogs" WHERE "startTime" > now() - make_interval(hours => 24) '
                            'GROUP BY 1 ORDER BY 1')
            out["litellm_hourly"] = [{"h": r[0], "calls": int(r[1]), "avg_ms": int(float(r[2])),
                                      "tokens": int(float(r[3] or 0))} for r in cur]
            cur = _obs_psql('SELECT "model", count(*), coalesce(round(avg("request_duration_ms")),0), '
                            'sum("total_tokens"), coalesce(round(sum("spend")::numeric,4),0) '
                            'FROM "LiteLLM_SpendLogs" WHERE "startTime" > now() - make_interval(hours => 24) '
                            'GROUP BY 1 ORDER BY 2 DESC LIMIT 6')
            out["litellm_models"] = [{"model": r[0], "calls": int(r[1]), "avg_ms": int(float(r[2])),
                                      "tokens": int(float(r[3] or 0)), "spend": float(r[4])} for r in cur]
    except Exception:
        pass
    try:
        rows = _obs_ch("SELECT count(*), coalesce(round(avg(dateDiff('ms',start_time,end_time))),0), "
                       "coalesce(round(sum(total_cost),4),0) FROM default.observations "
                       "WHERE type='GENERATION' AND start_time > now() - INTERVAL 24 HOUR")
        if rows and rows[0][0].isdigit():
            out["lf_ready"] = True
            out["lf_sum"] = {"calls": int(rows[0][0]), "avg_ms": int(float(rows[0][1])),
                             "cost": float(rows[0][2])}
            cur = _obs_ch("SELECT formatDateTime(toStartOfHour(start_time), '%m-%d %H:00'), count(*), "
                          "coalesce(round(avg(dateDiff('ms',start_time,end_time))),0) "
                          "FROM default.observations WHERE type='GENERATION' "
                          "AND start_time > now() - INTERVAL 24 HOUR GROUP BY 1 ORDER BY 1")
            out["lf_hourly"] = [{"h": r[0], "calls": int(r[1]), "avg_ms": int(float(r[2]))} for r in cur]
    except Exception:
        pass
    return out


def _wiz_proxy_get(path, timeout=10):
    """v3.8：向导服务 GET 同源代理（伸缩状态/日志）"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:8300" + path, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        return {"ok": False, "error": ("向导服务未响应: %s" % e)[:120]}


def _wiz_proxy_post(path, body, timeout=30):
    """v3.8：向导服务 POST 同源代理（扩容/缩容发起）"""
    try:
        req = urllib.request.Request("http://127.0.0.1:8300" + path,
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        return {"ok": False, "error": ("向导服务未响应: %s" % e)[:120]}


def wiz_status():
    now = time.time()
    if _WIZ["data"] is not None and now - _WIZ["ts"] < 15:
        return _WIZ["data"]
    try:
        with urllib.request.urlopen("http://127.0.0.1:8300/api/env", timeout=4) as r:
            _WIZ["data"] = json.loads(r.read().decode())
    except Exception as e:
        _WIZ["data"] = {"ok": False, "error": str(e)[:120]}
    _WIZ["ts"] = now
    return _WIZ["data"]


# ---- TB2 通道控制台探活（4.2c / v4.2：部署运维页外跳卡，15s 缓存） ----
_TB2 = {"ts": 0.0, "data": None}


def tb2_status():
    now = time.time()
    if _TB2["data"] is not None and now - _TB2["ts"] < 15:
        return _TB2["data"]
    try:
        with urllib.request.urlopen("http://127.0.0.1:8301/api/env", timeout=4) as r:
            _TB2["data"] = json.loads(r.read().decode())
    except Exception as e:
        _TB2["data"] = {"ok": False, "error": str(e)[:120]}
    _TB2["ts"] = now
    return _TB2["data"]


def _tb2_proxy_get(path, timeout=10):
    """4.2c 执行层融合：TB2 通道控制台 GET 同源代理（状态/日志）"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:8301" + path, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        return {"ok": False, "error": ("TB2 控制台未响应: %s" % e)[:120]}


def _tb2_proxy_post(path, body, timeout=30):
    """4.2c 执行层融合：TB2 通道控制台 POST 同源代理（单题试跑/门禁核对）"""
    try:
        req = urllib.request.Request("http://127.0.0.1:8301" + path,
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        return {"ok": False, "error": ("TB2 控制台未响应: %s" % e)[:120]}


# ---- 权威套件页（4.2c 执行层融合第一步）：与测试向导/测试集管理并列的二级子菜单 ----
# 定位：权威测试集（Harbor / terminal-bench-2 官方题面与判分，零改动）。
# 本页负责注册/调度/展示；判分主权在官方题集；基线刷新为人工拍板操作，仅在 :8301 控制台执行。
TB2SUITE_BODY = r"""
<div class="wrap">
  <div class="pagehead"><h2>权威套件 · TB2</h2>
    <span class="mut" style="font-size:12.5px">官方权威题集（判分文件零改动）· 本页负责注册 / 调度 / 展示 · 基线刷新为人拍板操作，仅在通道控制台执行</span>
    <a href="/testsets" style="margin-left:auto;font-size:13px;color:var(--blue);text-decoration:none">测试集管理 →</a>
    <a id="tb2ConsoleLink" href="#" target="_blank" style="font-size:13px;color:var(--blue);text-decoration:none">通道控制台 →</a>
  </div>

  <div class="panel" id="tb2Top">
    <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
      <h3 style="margin:0">通道状态</h3>
      <span id="tb2Ready" class="badge">探活中…</span>
      <span id="tb2Meta" class="mut" style="font-size:12.5px"></span>
      <button id="btnGate" style="margin-left:auto">门禁一键核对</button>
      <button id="btnRefresh">刷新</button>
    </div>
    <pre id="gateOut" hidden style="background:var(--blue-l);padding:10px;font-size:12px;overflow:auto;max-height:260px;margin-top:10px"></pre>
  </div>

  <div class="panel" style="margin-top:12px">
    <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
      <h3 style="margin:0">tier1 保留集（<span id="t1Count">0</span> 题）</h3>
      <span class="mut" style="font-size:12.5px">oracle = 官方参考解（必须满分，门禁锚点）· agent = 真实模型自主解题（能力摸底）</span>
      <span id="runState" class="mut" style="font-size:12.5px;margin-left:auto"></span>
    </div>
    <table style="margin-top:10px"><thead><tr>
      <th style="width:250px">任务</th><th style="width:180px">oracle 最新</th><th style="width:180px">agent 最新</th>
      <th style="width:150px">锚点</th><th>操作</th></tr></thead>
      <tbody id="t1Rows"><tr><td colspan="5" style="color:var(--mut)">加载中…</td></tr></tbody></table>
    <div class="hint">「oracle 试跑」验证判分通道健康（改过 harness / 镜像 / 配置后先跑它，绿了 agent 分数才可信）；「agent 试跑」经编排器用真实模型解题。锚点回退会被回归门禁拦截。</div>
  </div>

  <div class="panel" style="margin-top:12px">
    <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
      <h3 style="margin:0">质量×性能矩阵</h3>
      <span id="mxState" class="mut" style="font-size:12.5px">加载中…</span>
      <span class="mut" style="font-size:12.5px;margin-left:auto">每题：质量（reward）× 性能（wall / LLM 用量）</span>
    </div>
    <table style="margin-top:10px"><thead><tr>
      <th style="width:230px">任务</th><th style="width:84px">质量</th><th style="width:76px">wall</th>
      <th style="width:84px">LLM 调用</th><th style="width:150px">tokens(p/c/总)</th>
      <th style="width:92px">LLM 净耗时</th><th style="width:76px">LLM 占比</th><th>归因口径</th></tr></thead>
      <tbody id="mxRows"><tr><td colspan="8" style="color:var(--mut)">加载中…</td></tr></tbody></table>
    <div class="hint">数据源：TB2 报告 × LiteLLM 用量日志（时间窗归因，串行单飞前提下精确；窗重叠行已标记）。oracle 行无 LLM 用量（solve.sh 容器内执行）。升级 trace_session 精确归因。</div>
  </div>

  <div class="panel" style="margin-top:12px">
    <h3 style="margin:0">tier2 受限网登记（<span id="t2Count">0</span> 条）</h3>
    <table style="margin-top:10px"><thead><tr><th style="width:250px">任务</th><th>转出原因</th></tr></thead>
      <tbody id="t2Rows"><tr><td colspan="2" style="color:var(--mut)">加载中…</td></tr></tbody></table>
    <div class="hint">tier2 条目依赖受限外网站点（huggingface / download.pytorch.org 等），不参与保留集锚定；网络健康档双轨执行待 4.6 设计。</div>
  </div>

  <div class="panel" id="runPanel" hidden style="margin-top:12px">
    <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
      <h3 style="margin:0" id="runTitle">试跑</h3>
      <span id="runBadge" class="badge">…</span>
      <button id="btnCloseRun" style="margin-left:auto">收起</button>
    </div>
    <pre id="runLog" style="background:var(--blue-l);padding:10px;font-size:12px;overflow:auto;max-height:320px;margin-top:10px"></pre>
  </div>
</div>
<script>
(function(){
  var S=null, pollT=null, gateBusy=false;
  function $(i){return document.getElementById(i)}
  function j(u,o){return fetch(u,o).then(function(r){return r.json()})}
  function fmtTs(t){ if(!t) return "—";
    var m=String(t).match(/^(\d{4})(\d{2})(\d{2})[_T](\d{2}):?(\d{2}):?(\d{2})/);
    if(m) return m[1]+'-'+m[2]+'-'+m[3]+' '+m[4]+':'+m[5]+':'+m[6];
    try{ return new Date(t*1000).toLocaleString(); }catch(e){ return String(t); } }
  function fmtRep(r){ if(!r) return '<span class="mut">无记录</span>';
    var ok=Number(r.reward)===1;
    return '<span class="badge '+(ok?'ok':'bad')+'">'+(ok?'PASS':'FAIL')+'</span> '
      +(r.wall!=null?Math.round(r.wall)+'s ':'')
      +'<span class="mut" style="font-size:11.5px">'+fmtTs(r.ts)+'</span>'; }
  function anchor(t){
    var b=S.baseline||{};
    var o=!!(b.oracle&&String(b.oracle[t])==='1'), a=!!(b.agent&&String(b.agent[t])==='1');
    if(!o&&!a) return '<span class="mut">—</span>';
    var h=''; if(o) h+='<span class="badge ok">oracle 锚</span> ';
    if(a) h+='<span class="badge ok">agent 锚</span>'; return h; }
  function render(){
    if(!S||!S.ok){ $('tb2Ready').className='badge bad'; $('tb2Ready').textContent='通道未响应（:8301）';
      $('runState').textContent=''; return; }
    $('tb2Ready').className='badge ok'; $('tb2Ready').textContent='通道就绪';
    var b=S.baseline||{};
    var t1=(S.selection&&S.selection.tier1_offline)||[];
    var t2=(S.selection&&S.selection.tier2_restricted_net)||[];
    $('tb2Meta').textContent='基线锚点 oracle '+(b.oracle_anchors!=null?b.oracle_anchors:'—')+' · agent '
      +(b.agent_anchors!=null?b.agent_anchors:'—')+' · 登记任务 '+(t1.length+t2.length)+' 题'
      +(S.repo_version?(' · 主干 '+S.repo_version):'');
    $('tb2ConsoleLink').href='http://'+location.hostname+':8301';
    $('t1Count').textContent=t1.length;
    var rows='';
    t1.forEach(function(it){
      var t=it.task||it.name||String(it);
      var rep=(S.reports&&S.reports[t])||{};
      rows+='<tr><td><b>'+t+'</b>'+(it.level?' <span class="mut">'+it.level+'</span>':'')+'</td>'
        +'<td>'+fmtRep(rep.oracle)+'</td><td>'+fmtRep(rep.agent)+'</td><td>'+anchor(t)+'</td>'
        +'<td><button data-task="'+t+'" data-mode="oracle" class="runBtn"'+(S.running?' disabled':'')+'>oracle 试跑</button> '
        +'<button data-task="'+t+'" data-mode="agent" class="runBtn"'+(S.running?' disabled':'')+'>agent 试跑</button></td></tr>';
    });
    $('t1Rows').innerHTML=rows||'<tr><td colspan="5" class="mut">无条目</td></tr>';
    $('t2Count').textContent=t2.length;
    var r2='';
    t2.forEach(function(it){
      var t=it.task||it.name||String(it);
      var why=it.reason||it.note||it.why||'';
      r2+='<tr><td>'+t+'</td><td class="mut">'+why+'</td></tr>';
    });
    $('t2Rows').innerHTML=r2||'<tr><td colspan="2" class="mut">无登记条目</td></tr>';
    $('runState').textContent=S.running?('试跑中：'+(S.label||'')+'（单飞锁生效，请勿重复发起）'):'空闲';
    Array.prototype.forEach.call(document.querySelectorAll('.runBtn'),function(btn){
      btn.onclick=function(){ doRun(btn.getAttribute('data-task'),btn.getAttribute('data-mode')); };
    });
  }
  function load(){
    j('/api/tb2suite/state').then(function(x){ S=x; render();
      if(S&&S.ok&&S.running&&!pollT) startPoll();
    }).catch(function(){ S={ok:false}; render(); });
  }
  function startPoll(){
    if(pollT) clearInterval(pollT);
    $('runPanel').hidden=false;
    pollT=setInterval(function(){
      j('/api/tb2suite/state').then(function(x){ S=x; render();
        j('/api/tb2suite/log').then(function(l){
          $('runLog').textContent=(l.lines||[]).join(String.fromCharCode(10))||'…';
          $('runLog').scrollTop=$('runLog').scrollHeight;
        }).catch(function(){});
        if(S&&S.ok&&!S.running){
          clearInterval(pollT); pollT=null;
          $('runBadge').className='badge '+(S.returncode===0?'ok':'bad');
          $('runBadge').textContent='结束 rc='+(S.returncode==null?'—':S.returncode);
        } else if(S&&S.ok){
          $('runBadge').className='badge w'; $('runBadge').textContent='运行中…';
        }
      }).catch(function(){});
    },3000);
  }
  function doRun(task,mode){
    $('runPanel').hidden=false;
    $('runTitle').textContent=task+' · '+(mode==='oracle'?'oracle 参考解':'agent 真实模型');
    $('runBadge').className='badge w'; $('runBadge').textContent='发起中…'; $('runLog').textContent='';
    j('/api/tb2suite/run',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({task:task,mode:mode})})
      .then(function(r){
        if(!r||!r.ok){ $('runBadge').className='badge bad'; $('runBadge').textContent='发起失败';
          $('runLog').textContent=(r&&r.error)||'未知错误'; return; }
        $('runBadge').textContent='已受理'; startPoll();
      }).catch(function(e){
        $('runBadge').className='badge bad'; $('runBadge').textContent='网络错误';
        $('runLog').textContent=String(e);
      });
  }
  function fmtN(n){return n==null?'—':String(n).replace(/\B(?=(\d{3})+(?!\d))/g,',')}
  function mxRow(r){
    var q = r.mode==='oracle' ? '<span class="mut">—</span>' : (r.reward==null?'<span class="mut">—</span>'
      :(Number(r.reward)===1?'<span class="badge ok">PASS</span>':'<span class="badge bad">FAIL</span>'));
    if(r.mode==='oracle') return '<tr><td><b>'+r.task+'</b> <span class="mut">oracle</span></td>'
      +'<td>'+q+'</td><td>'+(r.wall!=null?Math.round(r.wall)+'s':'—')+'</td>'
      +'<td colspan="4" class="mut">参考解自检，无 LLM 用量</td><td class="mut">—</td></tr>';
    if(r.calls==null) return '<tr><td><b>'+r.task+'</b> <span class="mut">agent</span></td>'
      +'<td>'+q+'</td><td>'+(r.wall!=null?Math.round(r.wall)+'s':'—')+'</td>'
      +'<td colspan="4" class="mut">用量无记录（'+(r.t_start?'窗口缺数':'旧格式报告无 t_start')+'）</td>'
      +'<td class="mut">—</td></tr>';
    var ratio=(r.llm_sec&&r.wall)?Math.round(r.llm_sec/r.wall*100)+'%':'—';
    return '<tr><td><b>'+r.task+'</b> <span class="mut">agent</span></td><td>'+q+'</td>'
      +'<td>'+Math.round(r.wall)+'s</td><td>'+r.calls+'</td>'
      +'<td>'+fmtN(r.prompt_tokens)+' / '+fmtN(r.completion_tokens)+' / '+fmtN(r.total_tokens)+'</td>'
      +'<td>'+r.llm_sec+'s</td><td>'+ratio+'</td>'
      +'<td class="mut">'+(r.overlap?'<span class="badge bad">窗重叠</span> 时间窗':'时间窗')+'</td></tr>';
  }
  function loadMx(){
    j('/api/tb2suite/matrix').then(function(m){
      var st=$('mxState');
      if(!m||!m.ok){ st.textContent='矩阵不可用：'+((m&&m.error)||'未知'); return; }
      if(!m.db_ready){ st.textContent='用量库不可达（仅质量/耗时列）'; }
      else { var s=m.summary||{};
        st.textContent='agent 有数 '+s.agent_with_usage+'/'+s.agent_rows+' 行 · 合计 '
          +fmtN(s.total_calls)+' 次调用 / '+fmtN(s.total_tokens)+' tokens'
          +(s.mean_tokens_per_task?(' · 均 '+fmtN(s.mean_tokens_per_task)+' tokens/题'):'')
          +(s.mean_llm_ratio!=null?(' · LLM 净耗时占比均 '+Math.round(s.mean_llm_ratio*100)+'%'):''); }
      $('mxRows').innerHTML=(m.rows||[]).map(mxRow).join('')||'<tr><td colspan="8" class="mut">无报告</td></tr>';
    }).catch(function(){ $('mxState').textContent='矩阵加载失败'; });
  }
  $('btnRefresh').onclick=function(){ load(); loadMx(); };
  $('btnGate').onclick=function(){
    if(gateBusy) return;
    gateBusy=true; $('btnGate').disabled=true; var old=$('btnGate').textContent; $('btnGate').textContent='核对中…';
    $('gateOut').hidden=false; $('gateOut').textContent='正在核对保留集锚点…';
    j('/api/tb2suite/gate',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({mode:'check'})})
      .then(function(r){
        $('gateOut').textContent=JSON.stringify(r,null,2);
        $('btnGate').textContent=(r&&r.ok)?'门禁核对 PASS':'门禁核对 FAIL';
      }).catch(function(e){
        $('gateOut').textContent='核对请求失败：'+String(e); $('btnGate').textContent=old;
      }).then(function(){ gateBusy=false; $('btnGate').disabled=false; });
  };
  $('btnCloseRun').onclick=function(){ $('runPanel').hidden=true; };
  load(); loadMx();
})();
</script>
"""

TB2SUITE_HTML = _page_shell("权威套件 · TB2", "tb2suite", TB2SUITE_BODY)


# ---- v3.55：用户手册（工作空间 manual/ 随包分发，Portal 只做只读服务） ----
_MANUAL_DIR = "/opt/agentstack/manual"

# 手册章节定义：按 index.html 的实际结构编排
_MANUAL_GROUPS = [
    {"title": "手册导读", "items": [
        {"path": "index.html", "title": "文档站首页", "desc": "全部章节总入口"},
    ]},
    {"title": "使用手册（guide）", "items": [
        {"path": "guide/index.html", "title": "手册导读", "desc": "阅读顺序与章节导航"},
        {"path": "guide/01-overview.html", "title": "1 · 产品定位与能力全景", "desc": "系统能做什么、边界在哪"},
        {"path": "guide/02-architecture.html", "title": "2 · 系统架构与组件", "desc": "分层结构与13 个组件职责"},
        {"path": "guide/03-deploy.html", "title": "3 · 部署指南", "desc": "向导五步 / all-in-one / 命令行 / 验收"},
        {"path": "guide/04-portal.html", "title": "4 · 门户总览", "desc": "Portal 各页面导览"},
        {"path": "guide/05-testcenter.html", "title": "5 · 测试中心与测试集", "desc": "题库/ 套件 / 跑测 / 报告"},
        {"path": "guide/06-console.html", "title": "6 · 智能对话", "desc": "多轮会话与工具执行"},
        {"path": "guide/07-knowledge.html", "title": "7 · 知识库（RAG）", "desc": "摄取、检索、语料管理"},
        {"path": "guide/08-observability.html", "title": "8 · 可观测性", "desc": "Langfuse / Grafana / Prometheus"},
        {"path": "guide/09-ops.html", "title": "9 · 运维手册", "desc": "状态检查、重置、常见故障"},
        {"path": "guide/10-settings.html", "title": "10 · 系统配置", "desc": "模型接入 / 技能 / 凭据 / 推理模式"},
        {"path": "guide/11-faq.html", "title": "11 · 常见问题", "desc": "FAQ 与排障速查"},
        {"path": "guide/12-multiuser.html", "title": "12 · 多用户与隔离", "desc": "登录/容器池/隔离矩阵/安全边界"},
        {"path": "guide/13-scale.html", "title": "13 · 集群弹性", "desc": "placement 粒度/多沙箱部署/在线扩缩容"},
    ]},
    {"title": "Release 手册", "items": [
        {"path": "release/index.html", "title": "Release 手册导读", "desc": "版本与交付物说明"},
        {"path": "release/01-roadmap.html", "title": "1 · 路线图", "desc": "版本规划与迭代安排"},
        {"path": "release/02-history.html", "title": "2 · 迭代历史", "desc": "各版本变更记录"},
        {"path": "release/03-v355.html", "title": "3 · v3.55 阶段总结", "desc": "完整操作总结"},
        {"path": "release/04-v36.html", "title": "4 · v3.6 定版详解", "desc": "mock 化回环测试定版记录"},
        {"path": "release/05-v37.html", "title": "5 · v3.7 定版详解", "desc": "多用户与隔离定版记录"},
        {"path": "release/06-v38.html", "title": "6 · v3.8 定版详解", "desc": "集群弹性与大屏化定版记录"},
        {"path": "release/07-discipline.html", "title": "7 · 工程纪律", "desc": "沉淀的验证与发布规范"},
        {"path": "release/08-package.html", "title": "8 · 部署载荷说明", "desc": "包结构与校验方式"},
        {"path": "release/09-issues.html", "title": "9 · 已知问题", "desc": "遗留缺陷与规避方式"},
    ]},
]


# 英文手册目录（v4.35：manual/en/ 与中文树同构；标题与 manual/en 内页标题一致）
_MANUAL_GROUPS_EN = [
    {"title": "Manual", "items": [
        {"path": "index.html", "title": "Documentation home", "desc": "All chapters"},
    ]},
    {"title": "User guide", "items": [
        {"path": "guide/index.html", "title": "Guide", "desc": "Reading order and chapter navigation"},
        {"path": "guide/01-overview.html", "title": "1 · Product overview", "desc": "What the system does and where its limits are"},
        {"path": "guide/02-architecture.html", "title": "2 · Architecture and components", "desc": "Layers and the 13 component roles"},
        {"path": "guide/03-deploy.html", "title": "3 · Deployment guide", "desc": "Five-step wizard / all-in-one / CLI / acceptance"},
        {"path": "guide/04-portal.html", "title": "4 · Portal tour", "desc": "Every Portal page"},
        {"path": "guide/05-testcenter.html", "title": "5 · Test center and test sets", "desc": "Tasks / suites / runs / reports"},
        {"path": "guide/06-console.html", "title": "6 · Agent console", "desc": "Multi-turn sessions and tool execution"},
        {"path": "guide/07-knowledge.html", "title": "7 · Knowledge base（RAG）", "desc": "Ingest, retrieve, manage corpus"},
        {"path": "guide/08-observability.html", "title": "8 · Observability", "desc": "Langfuse / Grafana / Prometheus"},
        {"path": "guide/09-ops.html", "title": "9 · Operations runbook", "desc": "Health checks, reset, common failures"},
        {"path": "guide/10-settings.html", "title": "10 · Settings", "desc": "Model endpoints / skills / credentials / inference mode"},
        {"path": "guide/11-faq.html", "title": "11 · FAQ", "desc": "FAQ and quick troubleshooting"},
        {"path": "guide/12-multiuser.html", "title": "12 · Multi-user and isolation", "desc": "Login / container pool / isolation matrix / security boundary"},
        {"path": "guide/13-scale.html", "title": "13 · Cluster elasticity", "desc": "Placement granularity / multi-sandbox / online scaling"},
    ]},
    {"title": "Release manual", "items": [
        {"path": "release/index.html", "title": "Release manual", "desc": "Versions and deliverables"},
        {"path": "release/01-roadmap.html", "title": "1 · Roadmap", "desc": "Version planning and iterations"},
        {"path": "release/02-history.html", "title": "2 · Iteration history", "desc": "Change log by version"},
        {"path": "release/03-v355.html", "title": "3 · v3.55 retrospective", "desc": "in full"},
        {"path": "release/04-v36.html", "title": "4 · v3.6 in depth", "desc": "Mock-based loop testing release"},
        {"path": "release/05-v37.html", "title": "5 · v3.7 in depth", "desc": "Multi-user and isolation release"},
        {"path": "release/06-v38.html", "title": "6 · v3.8 in depth", "desc": "Cluster elasticity and dashboard release"},
        {"path": "release/07-discipline.html", "title": "7 · Engineering discipline", "desc": "Verification and release rules"},
        {"path": "release/08-package.html", "title": "8 · Release package", "desc": "Package layout and verification"},
        {"path": "release/09-issues.html", "title": "9 · Known issues", "desc": "Open defects and workarounds"},
    ]},
]


def manual_list(lang="zh"):
    """返回手册目录；同时标出哪些文件实际存在，便于发现分发缺失。

    v4.35：lang=en 时返回英文目录，路径前缀 en/（manual/en 与中文树同构）。
    """
    groups = _MANUAL_GROUPS
    prefix = ""
    if lang == "en":
        groups = _MANUAL_GROUPS_EN
        if os.path.isfile(os.path.join(_MANUAL_DIR, "en", "index.html")):
            prefix = "en/"
    out = []
    for g in groups:
        items = []
        for it in g["items"]:
            rel = prefix + it["path"]
            p = os.path.join(_MANUAL_DIR, rel)
            items.append(dict(it, path=rel, exists=os.path.isfile(p)))
        out.append({"title": g["title"], "items": items})
    return {"groups": out, "dir": _MANUAL_DIR, "lang": lang,
            "total": sum(len(g["items"]) for g in groups)}


def manual_send(path, ctype="text/html; charset=utf-8"):
    """送出手册文件。路径穿越防护：realpath 归一后必须落在 _MANUAL_DIR 内。"""
    rel = (path or "").lstrip("/")
    full = os.path.realpath(os.path.join(_MANUAL_DIR, rel))
    base = os.path.realpath(_MANUAL_DIR)
    if not (full == base or full.startswith(base + os.sep)):
        return None, "path not allowed"
    if not os.path.isfile(full):
        return None, "not found"
    with open(full, "rb") as f:
        return f.read(), ctype

class Handler(BaseHTTPRequestHandler):
    # 子类可覆盖：REWRITE_TO 为响应中绝对地址的改写目标；SUBPATH=True 时相对 Location 加前缀；
    # PROXY_ALL=True（同构端口模式）时整站转发、不剥 /lf 前缀；
    # UP_HOST/UP_PORT 为上游；INJECT 为转发时附加的请求头（如 Grafana auth.proxy 身份头）
    REWRITE_FROM = _LFC["origin"]
    REWRITE_TO = "/lf"
    SUBPATH = True
    PROXY_ALL = False
    AUTOLOGIN_TO = LF_PUBLIC + "/"
    UP_HOST, UP_PORT = LF_HOST, LF_PORT
    INJECT = {}

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(data)

    def _proxy_lf(self, method):
        """Langfuse 反向代理：/lf/* → 观测节点:3000/*。
        保留原始 Host（NextAuth origin 校验需要）；Set-Cookie 剥 Domain/Secure；
        Location 与页面内绝对地址改写为 /lf 前缀。"""
        if not self.PROXY_ALL and self.path == "/lf":
            self.send_response(301)
            self.send_header("Location", "/lf/")
            self.end_headers()
            return
        if self.PROXY_ALL:
            upstream = self.path
        else:
            upstream = self.path[len(LF_PREFIX):] or "/"
        fwd = {}
        for k in _LF_REQ_HEADERS:
            v = self.headers.get(k)
            if v is not None:
                fwd[k] = v
        fwd["Host"] = self.headers.get("Host") or "%s:%s" % (self.UP_HOST, self.UP_PORT)
        fwd.update(self.INJECT)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else None
            conn = http.client.HTTPConnection(self.UP_HOST, self.UP_PORT, timeout=30)
            conn.request(method, upstream, body=body, headers=fwd)
            resp = conn.getresponse()
            data = resp.read()
            self.send_response(resp.status, resp.reason)
            for k, v in resp.msg.items():
                if k.lower() in _LF_RESP_SKIP:
                    continue
                self.send_header(k, v)
            for c in (resp.msg.get_all("Set-Cookie") or []):
                parts = [p for p in c.split(";")
                         if not p.strip().lower().startswith(("domain=", "secure"))]
                self.send_header("Set-Cookie", "; ".join(parts))
            loc = resp.getheader("Location")
            if loc:
                newloc = loc.replace(self.REWRITE_FROM, self.REWRITE_TO)
                if self.SUBPATH and newloc.startswith("/") and not newloc.startswith(self.REWRITE_TO):
                    newloc = self.REWRITE_TO + newloc
                self.send_header("Location", newloc)
            ctype = (resp.getheader("Content-Type") or "").lower()
            if any(t in ctype for t in ("text/html", "javascript", "json")):
                if self.REWRITE_FROM.encode() in data:
                    data = _rewrite(data, self.REWRITE_FROM, self.REWRITE_TO)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            conn.close()
        except Exception as e:
            import sys
            print("[lf-proxy] %s %s -> %s" % (method, self.path, e), file=sys.stderr, flush=True)
            self._send(502, json.dumps({"error": str(e)[:200]}))

    def _redirect(self, loc):
        self.send_response(302)
        self.send_header("Location", loc)
        self.end_headers()

    def do_GET(self):
        # ---- v4.1：健康端点（白名单，无需登录）----
        # 联系设计 9.1：/health/live 恒 200；/health 恒 200 附明细；/healthz 等价 live。
        if self.path == "/healthz" or self.path == "/health/live":
            return self._send(200, json.dumps(
                {"status": "ok", "component": "portal", "version": RELEASE_VERSION}), "application/json")
        if self.path == "/health/ready" or self.path == "/health":
            return self._send(200, json.dumps(portal_health(), ensure_ascii=False),
                              "application/json; charset=utf-8")
        # ---- v3.7：登录页（白名单）----
        if self.path == "/login":
            msg = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "").get("e", [""])[0]
            cid, cb64 = _captcha_gen()
            err = "用户名或密码错误" if msg == "1" else ("验证码错误或已过期" if msg == "2" else "")
            html = (LOGIN_HTML.replace("__ERR__", err)
                    .replace("__CAPTCHA_ID__", cid).replace("__CAPTCHA_B64__", cb64)
                    .replace("__I18NHEAD__", _I18N_BOOT).replace("__I18NJS__", _I18N_JS))
            return self._send(200, html, "text/html; charset=utf-8")
        if self.path == "/i18n.js":
            # v4.35：界面词典与翻译引擎（chatui 独立页复用同一份，免重复维护）
            return self._send(200, I18N_JS_FILE, "application/javascript; charset=utf-8")
        if self.path == "/api/captcha/new":
            cid, cb64 = _captcha_gen()
            return self._send(200, json.dumps({"id": cid, "svg": cb64}))
        if self.path == "/logout":
            settings_api.auth_logout(_cookie_token(self.headers))
            return self._redirect("/login")
        # ---- v3.7：登录闸 ----
        gate = _auth_gate(self)
        if gate:
            if gate[2] == "redirect":
                return self._redirect(gate[1])
            return self._send(gate[0], gate[1], gate[2])
        if self.path == "/lf-autologin":  # Langfuse SSO 免登录入口
            token = lf_sso_login()
            if not token:
                return self._send(502, json.dumps({"error": "langfuse sso login failed"}))
            self.send_response(302)
            self.send_header("Location", self.AUTOLOGIN_TO)
            self.send_header("Set-Cookie",
                             "next-auth.session-token=%s; Path=/; HttpOnly; SameSite=Lax" % token)
            self.end_headers()
            return
        if self.path == "/lf" or self.path.startswith("/lf/"):
            return self._proxy_lf("GET")
        if self.path == "/settings":
            # v3.5：系统配置（模型接入 / 技能管理 / 主机凭据）
            self._send(200, SETTINGS_HTML, "text/html; charset=utf-8")
        elif self.path in ("/", "/index.html"):
            self._send(200, PAGE_HTML, "text/html; charset=utf-8")
        elif self.path == "/ops":
            # T3：部署与运维（环境状态卡 + 向导外跳入口 + 拓扑/服务导航迁入）
            self._send(200, OPS_HTML, "text/html; charset=utf-8")
        elif self.path == "/obs":
            # T3：观测分析（Langfuse/Grafana/Prometheus/Locust/LiteLLM SSO 聚合）
            self._send(200, OBS_HTML, "text/html; charset=utf-8")
        elif self.path == "/skills":
            self._send(200, SKILLS_HTML, "text/html; charset=utf-8")
        elif self.path == "/users":
            self._send(200, USERS_HTML, "text/html; charset=utf-8")
        elif self.path == "/cluster-scale":
            self._send(200, SCALE_HTML, "text/html; charset=utf-8")
        elif self.path == "/api/scale/state" or self.path == "/api/scale/log":
            self._send(200, json.dumps(_wiz_proxy_get(self.path), ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif self.path == "/api/me":
            tok = ""
            for kv in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = kv.strip().partition("=")
                if k == "as_session":
                    tok = v
            u = settings_api.auth_user_for_token(tok) if tok else None
            if u:
                self._send(200, json.dumps({"ok": True, "username": u.get("username"),
                                            "role": u.get("role"), "uid": u.get("id")},
                                           ensure_ascii=False), "application/json; charset=utf-8")
            else:
                self._send(200, json.dumps({"ok": False}), "application/json; charset=utf-8")
        elif self.path == "/api/wiz":
            # T3：部署向导 /api/env 同源代理（向导独立服务，进程边界不变）
            self._send(200, json.dumps(wiz_status(), ensure_ascii=False))
        elif self.path == "/api/tb2":
            # 4.2c：TB2 通道控制台 /api/env 同源代理（部署运维页外跳卡）
            self._send(200, json.dumps(tb2_status(), ensure_ascii=False))
        elif self.path == "/tb2suite":
            # 4.2c 执行层融合第一步：权威套件页（注册/调度/展示归测试中心，判分主权在官方题集）
            self._send(200, TB2SUITE_HTML, "text/html; charset=utf-8")
        elif self.path == "/api/tb2suite/state":
            self._send(200, json.dumps(_tb2_proxy_get("/api/state", timeout=10),
                                       ensure_ascii=False), "application/json; charset=utf-8")
        elif self.path == "/api/tb2suite/log":
            self._send(200, json.dumps(_tb2_proxy_get("/api/log", timeout=8),
                                       ensure_ascii=False), "application/json; charset=utf-8")
        elif self.path == "/api/tb2suite/matrix":
            # v4.2：质量×性能矩阵（控制台侧已 60s 缓存；psql 聚合首次可到 5s+）
            self._send(200, json.dumps(_tb2_proxy_get("/api/matrix", timeout=45),
                                       ensure_ascii=False), "application/json; charset=utf-8")
        elif self.path == "/api/manual/list":
            self._send(200, json.dumps(manual_list(_ui_lang(self.headers)), ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif self.path.startswith("/manual/"):
            rel = self.path[len("/manual/"):].split("?", 1)[0]
            ctype = ("text/html; charset=utf-8" if rel.endswith(".html")
                     else "text/css; charset=utf-8" if rel.endswith(".css")
                     else "application/javascript; charset=utf-8" if rel.endswith(".js")
                     else "image/png" if rel.endswith(".png")
                     else "image/jpeg" if rel.endswith((".jpg", ".jpeg"))
                     else "image/svg+xml" if rel.endswith(".svg")
                     else "application/octet-stream")
            data, err = manual_send(rel, ctype)
            if data is None:
                self._send(404, "manual not found: %s" % err)
            else:
                self._send(200, data, ctype)
        elif self.path == "/kb":
            # v3.4：知识库管理页（v0.8 移植回补）；组件未安装时降级提示页
            self._send(200, KB_HTML if KB_OK else KB_DOWN_HTML,
                       "text/html; charset=utf-8")
        elif self.path == "/api/kb/list":
            rc, out, err = _kb_ctl(["list", "--json"])
            if rc != 0:
                self._send(500, json.dumps({"error": (err or out)[-300:]}, ensure_ascii=False))
            else:
                self._send(200, json.dumps({"docs": json.loads(out)}, ensure_ascii=False))
        elif self.path == "/console":
            # T3：智能对话 = Portal 壳 + ChatUI iframe + 知识库检索侧板（外层注入，不动 ChatUI DOM）
            self._send(200, CONSOLE_HTML, "text/html; charset=utf-8")
        elif self.path == "/chatui_app":
            try:
                with open(CHATUI_FILE, "rb") as f:
                    _html = f.read().decode("utf-8", errors="replace")
                # v3.4：展示文案运行时注入（T1.4），消除 chatui 内硬编码 主节点/IP 文案
                _html = _html.replace(
                    "agent-01 编排:8000 → LLM 192.0.2.50:8001",
                    "%s 编排:8000 → LLM %s" % (_N_ORCH["name"], LLM_HOST))
                _html = _html.replace(
                    "外部 LLM API 192.0.2.50 无监控埋点",
                    "外部 LLM API %s 无监控埋点" % LLM_HOST.split(":")[0])
                # v3.4 补齐：L257-260 标签 + L345 NODE_ORDER（chatui 内剩余 5 处 a 系硬编码）
                _html = _html.replace(
                    "agent-02b · sandbox-runner(:8100)",
                    "%s · sandbox-runner(:8100)" % _N_SBX["name"])
                _html = _html.replace(
                    "agent-01 · MCP server 进程",
                    "%s · MCP server 进程" % _N_ORCH["name"])
                _html = _html.replace(
                    "agent-01 · skill 检索 / bge(:8081)",
                    "%s · skill 检索 / bge(:8081)" % _N_ORCH["name"])
                _html = _html.replace(
                    "agent-01 · LangGraph 编排(:8000)",
                    "%s · LangGraph 编排(:8000)" % _N_ORCH["name"])
                _html = _html.replace(
                    'const NODE_ORDER = ["agent-01","agent-02","agent-02b","agent-03"];',
                    'const NODE_ORDER = %s;' % json.dumps(
                        [_N_ORCH["name"], _N_DATA["name"], _N_SBX["name"], _N_OBS["name"]]))
                self._send(200, _html, "text/html; charset=utf-8")
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}))
        elif self.path.startswith("/reports/html/"):
            # v2.8：生成的 HTML 测试报告静态服务（basename 防路径穿越）
            fn = os.path.basename(urllib.parse.unquote(
                self.path.split("/reports/html/", 1)[1]))
            fp = os.path.join(TASKRUN_DIR, "reports", "html", fn)
            try:
                with open(fp, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except Exception:
                self._send(404, json.dumps({"error": "report not found"}))
        elif self.path.startswith("/api/kb/doc"):
            # v3.55：知识库文档查看（此前只有删除）
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            rel = (qs.get("path", [""])[0] or "").strip()
            if not rel:
                return self._send(400, json.dumps({"error": "缺少 path 参数"}, ensure_ascii=False))
            root = os.path.realpath(KB_CORPUS)
            # v3.55 fix9：/api/kb/list 返回的 source_path 是**绝对路径**，
            # 故同时接受「绝对路径（须在 KB_CORPUS 之下）」与「相对 KB_CORPUS 的路径」。
            if os.path.isabs(rel):
                target = os.path.realpath(rel)
            else:
                target = os.path.realpath(os.path.join(root, rel))
            if not target.startswith(root + os.sep) or not os.path.isfile(target):
                return self._send(404, json.dumps({"error": "文档不存在或路径不合法"}, ensure_ascii=False))
            ext = os.path.splitext(target)[1].lower()
            try:
                raw = open(target, "rb").read()
            except Exception as e:
                return self._send(500, json.dumps({"error": "读取失败: %s" % e}, ensure_ascii=False))
            if ext in (".md", ".txt", ".csv", ".json", ".log", ".yaml", ".yml"):
                try:
                    txt = raw.decode("utf-8")
                except UnicodeDecodeError:
                    txt = raw.decode("utf-8", "replace")
                limit = 200000
                return self._send(200, json.dumps(
                    {"ok": True, "kind": "text", "name": os.path.basename(target),
                     "text": txt if len(txt) <= limit else txt[:limit] + "\n…（已截断，共 %d 字符）" % len(txt)},
                    ensure_ascii=False))
            ct = {".pdf": "application/pdf",
                  ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                  ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                  ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                  ".html": "text/html; charset=utf-8"}.get(ext, "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Content-Disposition", "inline; filename*=UTF-8''%s"
                             % urllib.parse.quote(os.path.basename(target)))
            self.end_headers()
            self.wfile.write(raw)
            return
        elif self.path == "/api/settings/tool_rounds":
            # v3.8：读当前工具执行最大轮次（conf [orchestrator]，缺省 12）
            try:
                val, in_o = "", False
                for ln in open("/etc/agentstack/agentstack.conf", encoding="utf-8"):
                    if ln.startswith("["):
                        in_o = (ln.strip() == "[orchestrator]")
                    elif in_o and ln.strip().startswith("max_tool_rounds") and "=" in ln:
                        val = ln.split("=", 1)[1].strip().split("#")[0].strip()
                        break
                self._send(200, json.dumps({"value": int(val) if val.isdigit() else 12}))
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)[:120]}))
        elif self.path == "/api/orchestrator/health":
            try:
                import urllib.request as _ur
                with _ur.urlopen("http://127.0.0.1:8000/docs", timeout=5) as _r:
                    self._send(200, json.dumps({"ok": _r.status == 200}))
            except Exception:
                self._send(200, json.dumps({"ok": False}))
        elif self.path == "/api/artifacts":
            # v3.55：Agent 产物列举（沙箱工作区，跨节点经 ssh）；v3.7 按用户过滤
            try:
                u = _sess_user(self.headers)
                self._send(200, json.dumps(
                    list_artifacts(u["username"] if u else None), ensure_ascii=False))
            except Exception as e:
                self._send(500, json.dumps({"error": "列举失败: %s" % e}, ensure_ascii=False))
        elif self.path.startswith("/api/artifact/download"):
            # v3.55：产物下载（attachment，浏览器直接存盘）
            try:
                qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                rel = (qs.get("path", [""])[0] or "").strip()
                if not rel:
                    return self._send(400, json.dumps({"error": "缺少 path 参数"}, ensure_ascii=False))
                u = _sess_user(self.headers)
                raw = read_artifact(rel, u["username"] if u else None)
            except ValueError:
                return self._send(400, json.dumps({"error": "路径不合法"}, ensure_ascii=False))
            except FileNotFoundError:
                return self._send(404, json.dumps({"error": "文件不存在"}, ensure_ascii=False))
            except Exception as e:
                return self._send(500, json.dumps({"error": "读取失败: %s" % e}, ensure_ascii=False))
            name = os.path.basename(rel)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''%s"
                             % urllib.parse.quote(name))
            self.end_headers()
            self.wfile.write(raw)
        elif self.path == "/api/overview":
            self._send(200, json.dumps(build_overview(), ensure_ascii=False))
        elif self.path == "/api/version":
            self._send(200, json.dumps({"version": RELEASE_VERSION,
                                        "prom": _TOPO["prom"],
                                        "nodes": NODES}, ensure_ascii=False))
        elif self.path == "/api/health":
            # v4.1：全域聚合视图（总览健康卡）。与 agentstack-ctl health --json
            # 读同一份事实，避免两边结论不一致（设计文档 9.5）。
            self._send(200, json.dumps(_portal_health_aggregate(), ensure_ascii=False))
        elif self.path == "/api/settings/egress":
            # v4.1：出口白名单读取（写操作走 do_PUT；见 /api/settings/egress PUT 分支）
            self._send(200, json.dumps({"mode": _egress_mode(), "domains": _egress_domains()},
                                       ensure_ascii=False))
        elif self.path == "/api/home/tests":
            self._send(200, json.dumps(home_test_summary(), ensure_ascii=False))
        elif self.path == "/api/obs/llm":
            self._send(200, json.dumps(obs_llm_metrics(), ensure_ascii=False))
        elif self.path == "/api/obs/series":
            name_by_ip = {n["ip"]: n["name"] for n in NODES}
            node_cpu, ts1 = prom_range("100 * (1 - avg by (instance) (rate(node_cpu_seconds_total{mode='idle'}[5m])))")
            node_mem, _ = prom_range("100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)")
            cont_cpu, _ = prom_range('avg by (name) (rate(container_cpu_usage_seconds_total{image!=""}[5m])) * 100', "name")
            cont_mem, _ = prom_range('avg by (name) (container_memory_usage_bytes{image!=""})', "name")
            node_cpu = {name_by_ip.get(ip, ip): v for ip, v in node_cpu.items()}
            node_mem = {name_by_ip.get(ip, ip): v for ip, v in node_mem.items()}
            cont_cpu = {k.split("/", 1)[-1]: v for k, v in cont_cpu.items() if k and not k.startswith("k8s")}
            cont_mem = {k.split("/", 1)[-1]: [round(x / 1048576.0, 1) for x in v]
                        for k, v in cont_mem.items() if k and not k.startswith("k8s")}
            sbx = []
            for _ip in ("192.0.2.12", "192.0.2.20"):
                try:
                    p2 = subprocess.run(["ssh", "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
                                         "-o", "ConnectTimeout=6", "root@" + _ip,
                                         "docker ps --filter name=sandbox-u --format '{{.Names}}|{{.Status}}'"],
                                        capture_output=True, text=True, timeout=12)
                    for ln in (p2.stdout or "").splitlines():
                        ln = ln.strip()
                        if "|" in ln:
                            nm, stt = ln.split("|", 1)
                            sbx.append({"node": _ip, "container": nm,
                                        "user": nm.replace("sandbox-u", "", 1), "status": stt})
                except Exception:
                    pass
            self._send(200, json.dumps({"node_cpu": node_cpu, "node_mem": node_mem,
                                        "cont_cpu": cont_cpu, "cont_mem": cont_mem,
                                        "ts_axis": ts1, "sbx": sbx,
                                        "llm_ready": False, "lf_ready": False,
                                        "ts": int(time.time())}, ensure_ascii=False))
        elif self.path == "/api/series":
            expr = "100 * (1 - avg by (instance) (rate(node_cpu_seconds_total{mode='idle'}[5m])))"
            data, ts_axis = prom_range(expr)
            name_by_ip = {n["ip"]: n["name"] for n in NODES}
            series = {name_by_ip.get(ip, ip): vals for ip, vals in data.items()}
            self._send(200, json.dumps({"series": series, "ts_axis": ts_axis}, ensure_ascii=False))
        elif self.path.startswith("/api/sess"):
            try:
                qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                start = int(float(qs.get("start", ["0"])[0]))
                end = int(float(qs.get("end", ["0"])[0]))
                if end <= start:
                    end = start + 60
                self._send(200, json.dumps(build_session_metrics(start, end), ensure_ascii=False))
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)[:200]}))
        elif self.path.startswith("/api/registry/resolve"):
            _q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            _svc = (_q.get("service") or [""])[0].strip()
            _need = [x for x in ((_q.get("need") or [""])[0] or "").split(",") if x]
            if not _svc:
                self._send(400, json.dumps({"ok": False, "error": "service 必填"},
                                           ensure_ascii=False))
            else:
                self._send(200, json.dumps(_registry_resolve(_svc, _need),
                                           ensure_ascii=False))
        elif self.path == "/api/aigen":
            self._send(200, json.dumps(_aigen_get(), ensure_ascii=False))
        elif self.path == "/api/record/state":
            rc, resp = _api_record_state()
            self._send(rc, json.dumps(resp, ensure_ascii=False))
        elif self.path == "/api/recordings":
            rc, resp = _api_recordings_get()
            self._send(rc, json.dumps(resp, ensure_ascii=False))
        elif self.path == "/api/testtasks":
            tasks, refs, suites = _tt_scan()
            out = [{"id": t.get("id"), "name": t.get("name"), "level": t.get("level"),
                    "type": t.get("type"), "timeout": t.get("timeout"),
                    "tags": t.get("tags"), "query": t.get("query"),
                    "task": t, "suites": sorted(refs.get(t.get("id") or "", [])),
                    "n_judge": len(((t.get("expected") or {}).get("judge")) or []),
                    "ai_draft": bool(t.get("ai_draft"))}
                   for t in tasks]
            self._send(200, json.dumps({"tasks": out, "suites": suites,
                                        "types": _tt_types()}, ensure_ascii=False))
        elif self.path == "/api/testsuites":
            _, _, suites = _tt_scan()
            self._send(200, json.dumps({"suites": suites}, ensure_ascii=False))
        elif self.path.startswith("/api/criteria"):
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            tid = (qs.get("id", [""])[0])
            rc, resp = _api_criteria_get(tid)
            self._send(rc, json.dumps(resp, ensure_ascii=False))
        elif self.path.startswith("/api/dryruns"):
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            rc, resp = _api_dryruns_get(qs.get("id", [""])[0])
            self._send(rc, json.dumps(resp, ensure_ascii=False))
        elif self.path == "/api/stability/state":
            rc, resp = _api_stability_state()
            self._send(rc, json.dumps(resp, ensure_ascii=False))
        elif self.path == "/api/testsets/dryrun/state":
            # 批次3：单题试跑状态轮询端点
            self._send(200, json.dumps(_api_testsets_dryrun_state(), ensure_ascii=False))
        elif self.path.startswith("/api/testtasks/export"):
            # 批次2：保真 JSON / CSV / 模板 导出（?ids= 逗号分隔可选中过滤，仅 JSON/CSV）
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            ids = [x.strip() for x in (qs.get("ids", [""])[0]).split(",") if x.strip()]
            tasks, refs, suites = _tt_scan()
            dl = None
            if self.path.startswith("/api/testtasks/export/template.csv"):
                payload, dl = _EXPORT_CSV_TEMPLATE, "testtasks_template.csv"
            elif self.path.startswith("/api/testtasks/export.json"):
                if ids:
                    tasks = [t for t in tasks if t.get("id") in ids]
                    suites = [s for s in suites if set(s["tasks"]) <= set(ids)]
                    refs = {k: v for k, v in refs.items() if k in set(ids)}
                payload = json.dumps({
                    "kind": "agentstack-testtasks", "version": 1,
                    "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "tasks": tasks, "suites": suites, "types": _tt_types()},
                    ensure_ascii=False, indent=2)
                dl = "testtasks_%s.json" % time.strftime("%Y%m%d_%H%M%S")
            else:
                if ids:
                    tasks = [t for t in tasks if t.get("id") in ids]
                    refs = {k: v for k, v in refs.items() if k in set(ids)}
                # BOM 前缀：Excel 直接打开不乱码
                payload = "\ufeff" + _export_csv(tasks, refs)
                dl = "testtasks_%s.csv" % time.strftime("%Y%m%d_%H%M%S")
            data = payload.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Disposition",
                             'attachment; filename="%s"' % dl)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif self.path == "/testsets":
            self._send(200, TS_HTML, "text/html; charset=utf-8")
        elif self.path == "/testcenter":
            self._send(200, TEST_HTML, "text/html; charset=utf-8")
        elif self.path == "/api/testrun/state":
            self._send(200, json.dumps({"state": _tc_public_state(),
                                        "events": list(_TC_EVENTS)}, ensure_ascii=False))
        elif self.path == "/api/testrun/reports":
            self._send(200, json.dumps({"reports": _tc_reports()}, ensure_ascii=False))
        elif self.path == "/api/testrun/suites":
            self._send(200, json.dumps(_tc_suites(), ensure_ascii=False))
        elif self.path == "/api/testrun/trend":
            self._send(200, json.dumps(_tc_trend(), ensure_ascii=False))
        elif self.path.startswith("/api/testrun/report"):
            name = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else ""
                                         ).get("name", [""])[0]
            fn = os.path.basename(name)  # 只取文件名，防路径穿越
            p = os.path.join(TASKRUN_DIR, "reports", fn)
            if fn.endswith(".json") and os.path.isfile(p):
                with open(p, "rb") as f:
                    self._send(200, f.read())
            else:
                self._send(404, json.dumps({"error": "报告不存在"}))
        elif self.path.startswith("/api/testrun/stream"):
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            self._tc_stream((qs.get("mode") or ["window"])[0])
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def _tc_stream(self, mode):
        """SSE：任务事件 + 监控采样。mode=window 仅跑测窗口推送（默认）；mode=always 常驻。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        def send(obj):
            self.wfile.write(("data: %s\n\n" % json.dumps(obj, ensure_ascii=False)).encode())
            self.wfile.flush()

        try:
            # 快照先行：断线重连不丢事件（先全量后增量）
            send({"type": "snapshot", "state": _tc_public_state(),
                  "events": list(_TC_EVENTS)})
            idx = len(_TC_EVENTS)
            gen0 = _TC_GEN  # 代际对齐：跑测发起会清空事件列表，流需感知并重发快照（T4 修复）
            last_mon = last_tok = 0.0
            last_out = time.time()
            while True:
                now = time.time()
                if _TC_GEN != gen0:
                    gen0 = _TC_GEN
                    send({"type": "snapshot", "state": _tc_public_state(),
                          "events": list(_TC_EVENTS)})
                    idx = len(_TC_EVENTS)
                    last_out = now
                if idx < len(_TC_EVENTS):
                    done_seen = False
                    while idx < len(_TC_EVENTS):
                        ev = _TC_EVENTS[idx]
                        idx += 1
                        send(ev)
                        last_out = now
                        if ev.get("type") == "suite_done":
                            done_seen = True
                    if done_seen and mode == "window":
                        # 窗口模式：跑完等 8s（Langfuse 批量入库追平）再补收尾监控点后关闭
                        time.sleep(8)
                        lf = langfuse_window(_TC["started"] or time.time() - 60, time.time())
                        send({"type": "monitor",
                              "cpu": prom_query("100 * (1 - avg by (instance) (rate(node_cpu_seconds_total{mode='idle'}[30s])))"),
                              "mem": prom_query("100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)"),
                              "tokens": (lf or {}).get("total_tokens"), "final": True})
                        send({"type": "close"})
                        break
                active = _TC["status"] in ("running", "starting")
                if (active or mode == "always") and now - last_mon >= 5:
                    last_mon = now
                    last_out = now
                    mon = {"type": "monitor",
                           "cpu": prom_query("100 * (1 - avg by (instance) (rate(node_cpu_seconds_total{mode='idle'}[30s])))"),
                           "mem": prom_query("100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)")}
                    if now - last_tok >= 15:
                        last_tok = now
                        lf = langfuse_window(_TC["started"] or now - 60, now)
                        mon["tokens"] = (lf or {}).get("total_tokens")
                    send(mon)
                elif now - last_out >= 15:  # 心跳保活（注释行，前端不可见）
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_out = now
                time.sleep(1)
        except (BrokenPipeError, ConnectionResetError):
            pass  # 前端断开属正常
        except Exception:
            pass

    def do_POST(self):
        # ---- v3.8：伸缩发起同源代理（转发向导 :8300）----
        if self.path in ("/api/scale/out", "/api/scale/in"):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            except Exception:
                body = {}
            self._send(200, json.dumps(_wiz_proxy_post(self.path, body), ensure_ascii=False),
                       "application/json; charset=utf-8")
            return
        # ---- 4.2c 执行层融合：权威套件代理（单题试跑 / 门禁核对 → :8301）----
        # 基线刷新不代理：人拍板（confirm:true）仅限通道控制台，Portal 侧不提供入口
        if self.path in ("/api/tb2suite/run", "/api/tb2suite/gate"):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            except Exception:
                body = {}
            task = str(body.get("task", ""))
            mode = str(body.get("mode", ""))
            okc = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-")
            if self.path.endswith("/run"):
                if mode not in ("oracle", "agent") or not task or not all(c in okc for c in task):
                    self._send(200, json.dumps({"ok": False, "error": "非法 task/mode"},
                                               ensure_ascii=False),
                               "application/json; charset=utf-8")
                    return
                target, tout = "/run", 20
            else:
                if mode != "check":
                    self._send(200, json.dumps({"ok": False,
                                                "error": "本页仅支持门禁核对（基线刷新为人工拍板操作，请在通道控制台执行）"},
                                               ensure_ascii=False),
                               "application/json; charset=utf-8")
                    return
                target, tout = "/gate", 120
            self._send(200, json.dumps(_tb2_proxy_post(target, body, timeout=tout), ensure_ascii=False),
                       "application/json; charset=utf-8")
            return
        # ---- v3.7：登录提交（白名单）----
        if self.path == "/login-submit":
            length = int(self.headers.get("Content-Length") or 0)
            form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
            # v3.8：验证码校验——浏览器表单带 captcha_id 则强制；API 客户端（taskrun 多用户等）不带字段豁免
            if "captcha_id" in form and not _captcha_verify(
                    form.get("captcha_id", [""])[0], form.get("captcha_code", [""])[0]):
                return self._redirect("/login?e=2")
            u = settings_api.auth_verify(form.get("u", [""])[0], form.get("p", [""])[0])
            if not u:
                return self._redirect("/login?e=1")
            ttl = 30 * 86400 if form.get("remember", [""])[0] == "1" else None
            token = settings_api.auth_session_create(u["uid"], ttl) if ttl else settings_api.auth_session_create(u["uid"])
            if not token:
                return self._redirect("/login?e=1")
            self.send_response(302)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie", "as_session=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d"
                             % (token, ttl or settings_api.AUTH_TTL_SEC))
            self.end_headers()
            return
        # ---- v3.7：登录闸 ----
        gate = _auth_gate(self)
        if gate:
            if gate[2] == "redirect":
                return self._redirect(gate[1])
            return self._send(gate[0], gate[1], gate[2])
        # ---- v3.8：产物删除（登录用户，仅限本人工作区文件）----
        if self.path == "/api/artifact/delete":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            except Exception:
                body = {}
            rel = (body.get("path") or "").strip()
            if not rel:
                return self._send(400, json.dumps({"error": "缺少 path 参数"}, ensure_ascii=False))
            u = _sess_user(self.headers)
            if not u:
                return self._send(401, json.dumps({"error": "未登录"}, ensure_ascii=False))
            try:
                delete_artifact(rel, u["username"])
                return self._send(200, json.dumps({"ok": True}, ensure_ascii=False))
            except FileNotFoundError:
                return self._send(404, json.dumps({"error": "文件不存在"}, ensure_ascii=False))
            except ValueError:
                return self._send(400, json.dumps({"error": "路径不合法"}, ensure_ascii=False))
            except Exception as e:
                return self._send(500, json.dumps({"error": "删除失败: %s" % e}, ensure_ascii=False))
        # ---- v3.8：工具执行最大轮次（admin；写 conf + 编排器 .env，重启编排器后生效）----
        if self.path == "/api/settings/tool_rounds":
            _ru = _sess_user(self.headers)
            if not _ru or _ru.get("role") != "admin":
                return self._send(403, json.dumps({"error": "需要 admin 角色"}))
            try:
                _n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(_n).decode("utf-8")) if _n else {}
            except Exception:
                body = {}
            try:
                val = int(str(body.get("value", "")).strip())
            except Exception:
                return self._send(400, json.dumps({"error": "value 必须是整数"}, ensure_ascii=False))
            if not (1 <= val <= 50):
                return self._send(400, json.dumps({"error": "取值范围 1-50"}, ensure_ascii=False))
            _CP = "/etc/agentstack/agentstack.conf"
            _lines = open(_CP, encoding="utf-8").read().splitlines(keepends=True)
            _out, _in_o = [], False
            for ln in _lines:                      # 先移除 [orchestrator] 内旧值
                if ln.startswith("["):
                    _in_o = (ln.strip() == "[orchestrator]")
                if _in_o and ln.strip().startswith("max_tool_rounds"):
                    continue
                _out.append(ln)
            _out2, _done = [], False
            for ln in _out:                        # 再插到 sandbox_url 行后（必在 [orchestrator] 段内）
                _out2.append(ln)
                if (not _done) and ln.strip().startswith("sandbox_url") and "=" in ln:
                    _out2.append("max_tool_rounds = %d\n" % val)
                    _done = True
            if not _done:
                _out2.append("max_tool_rounds = %d\n" % val)
            open(_CP, "w", encoding="utf-8").writelines(_out2)
            _EP = "/opt/agentstack/orchestrator/.env"
            _el = open(_EP, encoding="utf-8").read().splitlines(keepends=True)
            _eo, _ed = [], False
            for ln in _el:
                if ln.startswith("MAX_TOOL_ROUNDS=") and not _ed:
                    _eo.append("MAX_TOOL_ROUNDS=%d\n" % val); _ed = True
                else:
                    _eo.append(ln)
            if not _ed:
                if _eo and not _eo[-1].endswith("\n"):
                    _eo[-1] += "\n"
                _eo.append("MAX_TOOL_ROUNDS=%d\n" % val)
            open(_EP, "w", encoding="utf-8").writelines(_eo)
            return self._send(200, json.dumps({"ok": True, "value": val,
                "hint": "已保存，需重启编排器后生效"}, ensure_ascii=False))
        # ---- v3.8：编排器重启（admin；与 Portal 重启同款后台重启）----
        if self.path == "/api/orchestrator/restart":
            _ru = _sess_user(self.headers)
            if not _ru or _ru.get("role") != "admin":
                return self._send(403, json.dumps({"error": "需要 admin 角色"}))
            import subprocess as _sp
            _sp.Popen("sleep 2; systemctl restart agent-orchestrator", shell=True,
                      stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, start_new_session=True)
            return self._send(200, json.dumps({"ok": True}))
        # ---- v3.8：Portal 服务重启（admin 限定）----
        if self.path == "/api/portal/restart":
            _ru = _sess_user(self.headers)
            if not _ru or _ru.get("role") != "admin":
                return self._send(403, json.dumps({"error": "需要 admin 角色"}))
            import subprocess as _sp
            _sp.Popen("sleep 2; systemctl restart agent-portal", shell=True,
                      stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, start_new_session=True)
            self._send(200, json.dumps({"ok": True, "msg": "Portal 将在 2 秒后重启，预计 10 秒内恢复"}))
            return
        # ---- v3.7：用户管理 API（admin 限定）----
        if self.path.startswith("/api/users"):
            user = _sess_user(self.headers)
            if not user or user.get("role") != "admin":
                return self._send(403, json.dumps({"error": "需要 admin 角色"}))
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8", "replace")) if length else {}
            if self.path == "/api/users/list":
                return self._send(200, json.dumps(settings_api.users_list(), ensure_ascii=False))
            if self.path == "/api/users/create":
                return self._send(200, json.dumps(
                    settings_api.auth_create_user(body.get("username"), body.get("password"),
                                                  body.get("role", "user")), ensure_ascii=False))
            if self.path == "/api/users/resetpw":
                return self._send(200, json.dumps(
                    settings_api.auth_reset_password(body.get("username"), body.get("password")),
                    ensure_ascii=False))
            return self._send(404, json.dumps({"error": "not found"}))
        if self.path.startswith("/api/kb/"):
            # ---- 知识库 API（v3.2 K4 / v3.4 移植回补）----
            if self.path.startswith("/api/kb/ingest"):
                qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                name = os.path.basename(qs.get("name", [""])[0])
                # http.server 以 latin-1 解码请求行：浏览器走 %XX 编码不受影响；
                # 若客户端直接发原始 UTF-8 字节则出现 mojibake，此处自愈还原
                try:
                    name = name.encode("latin-1").decode("utf-8")
                except (UnicodeEncodeError, UnicodeDecodeError):
                    pass
                if not name:
                    return self._send(400, json.dumps({"error": "缺少 name 参数"}, ensure_ascii=False))
                length = int(self.headers.get("Content-Length") or 0)
                data = self.rfile.read(length) if length else b""
                os.makedirs(KB_CORPUS, exist_ok=True)
                fp = os.path.join(KB_CORPUS, name)
                with open(fp, "wb") as f:
                    f.write(data)
                try:
                    rc, out, err = _kb_ctl(["ingest", fp])
                except subprocess.TimeoutExpired:
                    return self._send(504, json.dumps({"error": "摄取超时"}, ensure_ascii=False))
                lines = [ln for ln in (out or "").strip().splitlines() if ln.strip()]
                self._send(200 if rc == 0 else 500, json.dumps(
                    {"ok": rc == 0, "output": lines[-1] if lines else (err or "")[-200:]},
                    ensure_ascii=False))
                return
            if self.path == "/api/kb/delete":
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length) or b"{}")
                except Exception:
                    return self._send(400, json.dumps({"error": "bad json"}))
                sp = str(body.get("source_path") or "")
                if not sp.startswith(KB_CORPUS + "/"):
                    return self._send(400, json.dumps(
                        {"error": "仅允许删除 corpus 目录内文档"}, ensure_ascii=False))
                rc, out, err = _kb_ctl(["delete", sp, "--json"])
                self._send(200 if rc == 0 else 500, json.dumps({"ok": rc == 0}, ensure_ascii=False))
                return
            if self.path == "/api/kb/search":
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length) or b"{}")
                except Exception:
                    return self._send(400, json.dumps({"error": "bad json"}))
                q = str(body.get("query") or "").strip()
                try:
                    k = max(1, min(int(body.get("k") or 5), 10))
                except (TypeError, ValueError):
                    k = 5
                if not q:
                    return self._send(400, json.dumps({"error": "query 为空"}, ensure_ascii=False))
                try:
                    rc, out, err = _kb_ctl(["search", q, "-k", str(k), "--json"])
                except subprocess.TimeoutExpired:
                    return self._send(504, json.dumps({"error": "检索超时"}, ensure_ascii=False))
                if rc != 0:
                    return self._send(500, json.dumps({"error": (err or out)[-300:]}, ensure_ascii=False))
                self._send(200, json.dumps({"ok": True, "hits": json.loads(out)}, ensure_ascii=False))
                return
        if self.path.startswith("/api/settings/"):
            # v3.5：系统配置服务层
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                return self._send(400, json.dumps({"ok": False, "error": "bad json"}))
            code, payload = settings_api.dispatch(self.path, body)
            return self._send(code, json.dumps(payload, ensure_ascii=False),
                               "application/json; charset=utf-8")
        if self.path == "/api/testtasks":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                return self._send(400, json.dumps({"error": "bad json"}))
            try:
                rc, resp = _api_testtasks(body)
            except Exception as e:
                rc, resp = 500, {"ok": False, "error": str(e)[:200]}
            self._send(rc, json.dumps(resp, ensure_ascii=False))
            return
        if self.path == "/api/aigen":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                return self._send(400, json.dumps({"error": "bad json"}))
            try:
                rc, resp = _aigen_post(body)
            except Exception as e:
                rc, resp = 500, {"ok": False, "error": str(e)[:200]}
            self._send(rc, json.dumps(resp, ensure_ascii=False))
            return
        if self.path in ("/api/record", "/api/record/cancel", "/api/publish"):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                return self._send(400, json.dumps({"error": "bad json"}))
            try:
                if self.path == "/api/record":
                    rc, resp = _api_record_start(body)
                elif self.path == "/api/record/cancel":
                    rc, resp = _api_record_cancel()
                else:
                    rc, resp = _api_publish_post(body)
            except Exception as e:
                rc, resp = 500, {"ok": False, "error": str(e)[:200]}
            self._send(rc, json.dumps(resp, ensure_ascii=False))
            return
        if self.path == "/api/testsuites":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                return self._send(400, json.dumps({"error": "bad json"}))
            try:
                rc, resp = _api_testsuites(body)
            except Exception as e:
                rc, resp = 500, {"ok": False, "error": str(e)[:200]}
            self._send(rc, json.dumps(resp, ensure_ascii=False))
            return
        if self.path == "/api/testtypes":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                return self._send(400, json.dumps({"error": "bad json"}))
            try:
                rc, resp = _api_testtypes(body)
            except Exception as e:
                rc, resp = 500, {"ok": False, "error": str(e)[:200]}
            self._send(rc, json.dumps(resp, ensure_ascii=False))
            return
        if self.path in ("/api/criteria/apply", "/api/stability",
                         "/api/stability/cancel"):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                return self._send(400, json.dumps({"error": "bad json"}))
            try:
                if self.path == "/api/criteria/apply":
                    rc, resp = _api_criteria_apply(body)
                elif self.path == "/api/stability/cancel":
                    rc, resp = _api_stability_cancel()
                else:
                    rc, resp = _api_stability_start(body)
            except Exception as e:
                rc, resp = 500, {"ok": False, "error": str(e)[:200]}
            self._send(rc, json.dumps(resp, ensure_ascii=False))
            return
        if self.path == "/api/testsets/dryrun":
            # 批次3：发起单题试跑（全局互斥：跑测中拒绝 / 试跑单槽）
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                return self._send(400, json.dumps({"error": "bad json"}))
            try:
                rc, resp = _api_testsets_dryrun(body)
            except Exception as e:
                rc, resp = 500, {"ok": False, "error": str(e)[:200]}
            self._send(rc, json.dumps(resp, ensure_ascii=False))
            return
        if self.path in ("/api/testsets/import", "/api/testsets/import_commit"):
            # 批次2：预览确认制导入。preview 只校验不写盘；commit 服务端重解析后只写合法条目
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                return self._send(400, json.dumps({"error": "bad json"}))
            fn = _api_testio_preview if self.path == "/api/testsets/import" else _api_testio_commit
            try:
                rc, resp = fn(body)
            except Exception as e:
                rc, resp = 500, {"ok": False, "error": str(e)[:200]}
            self._send(rc, json.dumps(resp, ensure_ascii=False))
            return
        if self.path == "/api/testrun/start":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                return self._send(400, json.dumps({"error": "bad json"}))
            if _rec.busy():
                return self._send(409, json.dumps(
                    {"ok": False, "error": "一键录制进行中（%s），通道正在录制/回放，暂不能跑测"
                     % (_rec.state().get("id") or "")}, ensure_ascii=False))
            target = str(body.get("target") or "").strip()
            try:
                conc = max(1, min(int(body.get("conc") or 1), 64))
            except (TypeError, ValueError):
                conc = 1
            try:
                vusers = max(1, min(int(body.get("vusers") or 1), 16))
            except (TypeError, ValueError):
                vusers = 1
            ok, err = _tc_start(target, conc, vusers)
            self._send(200 if ok else 409, json.dumps(
                {"ok": ok, "error": err}, ensure_ascii=False))
            return
        if self.path == "/api/testrun/mkreport":
            # v2.8：对既有报告 JSON 手动补生成 HTML（如旧报告或生成失败时）
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                return self._send(400, json.dumps({"error": "bad json"}))
            fn = os.path.basename(str(body.get("file") or ""))
            src = os.path.join(TASKRUN_DIR, "reports", fn)
            if not fn.endswith(".json") or not os.path.isfile(src):
                return self._send(404, json.dumps({"error": "report not found"}))
            try:
                rg = subprocess.run(
                    [sys.executable, os.path.join(TASKRUN_DIR, "reportgen.py"), src],
                    capture_output=True, text=True, timeout=180)
                if rg.returncode != 0:
                    return self._send(500, json.dumps(
                        {"error": (rg.stderr or "reportgen failed")[-200:]}))
                self._send(200, json.dumps(
                    {"ok": True, "html": "/reports/html/" + fn[:-5] + ".html"}))
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)[:200]}))
            return
        if self.path == "/lf" or self.path.startswith("/lf/"):
            return self._proxy_lf("POST")
        if self.path == "/task":  # 反向代理到 orchestrator（v3.7：身份注入）
            try:
                user = _sess_user(self.headers)
                if not user:
                    return self._send(401, json.dumps({"error": "未登录或会话过期"}))
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length) if length else b""
                try:
                    payload = json.loads(body.decode("utf-8", "replace")) if body else {}
                except Exception:
                    payload = {}
                payload["user_id"] = user["username"]   # 服务端注入，客户端传入值丢弃
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(ORCH, data=body,
                                             headers={"Content-Type": "application/json",
                                                      "X-Internal-Token": INTERNAL_TOKEN},
                                             method="POST")
                with urllib.request.urlopen(req, timeout=300) as r:
                    self._send(r.status, r.read())
            except Exception as e:
                self._send(502, json.dumps({"error": str(e)[:200]}))
        elif self.path == "/task/stream":  # SSE 流式反代（v3.8：控制台逐段输出）
            conn = None
            try:
                user = _sess_user(self.headers)
                if not user:
                    return self._send(401, json.dumps({"error": "未登录或会话过期"}))
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length) if length else b""
                try:
                    payload = json.loads(body.decode("utf-8", "replace")) if body else {}
                except Exception:
                    payload = {}
                payload["user_id"] = user["username"]   # 服务端注入，客户端传入值丢弃
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=330)
                conn.request("POST", "/task/stream", body=body,
                             headers={"Content-Type": "application/json",
                                      "Accept": "text/event-stream",
                                      "X-Internal-Token": INTERNAL_TOKEN})
                resp = conn.getresponse()
                if resp.status != 200:
                    return self._send(resp.status, resp.read())
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                while True:
                    chunk = resp.read(256)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass   # 客户端提前断开属正常
            except Exception as e:
                try:
                    self._send(502, json.dumps({"error": str(e)[:200]}))
                except Exception:
                    pass
            finally:
                if conn:
                    try: conn.close()
                    except Exception: pass
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def do_PUT(self):
        if self.path == "/lf" or self.path.startswith("/lf/"):
            return self._proxy_lf("PUT")
        if self.path == "/api/settings/egress":
            # v4.1：出口白名单写入（mode 切换 + add/remove 域）。与 CLI 共用同一份 ACL。
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8", "replace")) if n else {}
            except Exception as e:
                return self._send(400, json.dumps({"error": "bad json: %s" % e}))
            try:
                _egress_write(body)
            except Exception as e:
                return self._send(500, json.dumps({"error": str(e)}))
            return self._send(200, json.dumps(
                {"ok": True, "mode": _egress_mode(), "domains": _egress_domains()},
                ensure_ascii=False))
        self._send(404, json.dumps({"error": "not found"}))

    def do_DELETE(self):
        if self.path == "/lf" or self.path.startswith("/lf/"):
            return self._proxy_lf("DELETE")
        self._send(404, json.dumps({"error": "not found"}))

    def do_PATCH(self):
        if self.path == "/lf" or self.path.startswith("/lf/"):
            return self._proxy_lf("PATCH")
        self._send(404, json.dumps({"error": "not found"}))


class LFHandler(Handler):
    """Langfuse 同构代理端口（控制节点:3000 → 观测节点:3000）专用：整站透明转发 + /lf-autologin。
    同构（同路径层级）下 Next.js 根相对资源 /_next、/api 天然落在本端口，无需前缀改写。"""
    REWRITE_FROM = _LFC["origin"]
    REWRITE_TO = LF_PUBLIC
    SUBPATH = False
    PROXY_ALL = True
    UP_HOST, UP_PORT = LF_HOST, LF_PORT
    AUTOLOGIN_TO = "/"

    def do_GET(self):
        if self.path == "/lf-autologin":
            token = lf_sso_login()
            if not token:
                return self._send(502, json.dumps({"error": "langfuse sso login failed"}))
            self.send_response(302)
            self.send_header("Location", self.AUTOLOGIN_TO)
            self.send_header("Set-Cookie",
                             "next-auth.session-token=%s; Path=/; HttpOnly; SameSite=Lax" % token)
            self.end_headers()
            return
        return self._proxy_lf("GET")

    def do_POST(self):
        return self._proxy_lf("POST")

    def do_PUT(self):
        return self._proxy_lf("PUT")

    def do_DELETE(self):
        return self._proxy_lf("DELETE")

    def do_PATCH(self):
        return self._proxy_lf("PATCH")


class GFHandler(Handler):
    """Grafana 同构代理端口（控制节点:3400 → 观测节点:3300）。
    Grafana 侧开启 auth.proxy，转发时注入 X-WEBAUTH-USER: admin，
    Grafana 自动以该身份建立/续期会话——免密码、会话常青，等效 SSO 直达。"""
    REWRITE_FROM = GF_ORIGIN
    REWRITE_TO = "http://%s:%s" % (SELF_IP, GF_PROXY_PORT)
    SUBPATH = False
    PROXY_ALL = True
    _gfo = urllib.parse.urlparse(GF_ORIGIN)
    UP_HOST, UP_PORT = _gfo.hostname, _gfo.port or 80
    INJECT = {"X-WEBAUTH-USER": "admin"}

    def do_GET(self):
        return self._proxy_lf("GET")

    def do_POST(self):
        return self._proxy_lf("POST")

    def do_PUT(self):
        return self._proxy_lf("PUT")

    def do_DELETE(self):
        return self._proxy_lf("DELETE")

    def do_PATCH(self):
        return self._proxy_lf("PATCH")


class LTHandler(Handler):
    """LiteLLM UI 同构代理端口（控制节点:4100 → 本机 4000）：整站透明转发 + /lt-autologin。
    autologin 代填 form 登录，把 303 响应中的会话 cookie（token=<JWT>）种给浏览器。"""
    REWRITE_FROM = "http://127.0.0.1:4000"
    REWRITE_TO = LT_PUBLIC
    SUBPATH = False
    PROXY_ALL = True
    UP_HOST, UP_PORT = "127.0.0.1", 4000

    def do_GET(self):
        if self.path == "/lt-autologin":
            cookies = litellm_sso_login()
            if not cookies:
                return self._send(502, json.dumps({"error": "litellm sso login failed"}))
            self.send_response(302)
            self.send_header("Location", "/ui/")
            for c in cookies:
                self.send_header("Set-Cookie", c)
            self.end_headers()
            return
        return self._proxy_lf("GET")

    def do_POST(self):
        return self._proxy_lf("POST")

    def do_PUT(self):
        return self._proxy_lf("PUT")

    def do_DELETE(self):
        return self._proxy_lf("DELETE")

    def do_PATCH(self):
        return self._proxy_lf("PATCH")


def _run_lf_proxy():
    """Langfuse 同构代理（控制节点:3000 → 观测节点:3000），独立线程运行。"""
    try:
        s = ThreadingHTTPServer(("0.0.0.0", LF_PROXY_PORT), LFHandler)
        print("Langfuse 代理已启动: http://0.0.0.0:%d -> %s:%s" % (LF_PROXY_PORT, LF_HOST, LF_PORT))
        s.serve_forever()
    except Exception as e:
        print("Langfuse 代理启动失败(端口 %s 被占?): %s" % (LF_PROXY_PORT, e))


def _run_gf_proxy():
    """Grafana 同构代理（控制节点:3400 → 观测节点:3300，auth.proxy 身份注入），独立线程运行。"""
    try:
        s = ThreadingHTTPServer(("0.0.0.0", GF_PROXY_PORT), GFHandler)
        print("Grafana 代理已启动: http://0.0.0.0:%d -> %s (X-WEBAUTH-USER)" % (GF_PROXY_PORT, GF_ORIGIN))
        s.serve_forever()
    except Exception as e:
        print("Grafana 代理启动失败(端口 %s 被占?): %s" % (GF_PROXY_PORT, e))


def _run_lt_proxy():
    """LiteLLM UI 同构代理（控制节点:4100 → 本机 4000），独立线程运行。"""
    try:
        s = ThreadingHTTPServer(("0.0.0.0", LT_PROXY_PORT), LTHandler)
        print("LiteLLM UI 代理已启动: http://0.0.0.0:%d -> 127.0.0.1:4000" % LT_PROXY_PORT)
        s.serve_forever()
    except Exception as e:
        print("LiteLLM UI 代理启动失败(端口 %s 被占?): %s" % (LT_PROXY_PORT, e))


EX_CONFIG = 78


def _config_guard():
    """v4.1：Portal 启动前的最小配置校验。

    Portal 的 A 级项只有 INTERNAL_TOKEN 一个（缺了它，/task 代理必然 401，
    页面看起来正常但所有任务都失败——这正是最难排查的一类故障），
    所以这里不引入 orchestrator/app/config_guard.py 那份完整规格表（跨包依赖更脆），
    只复刻同一条判定规则：非空 + 非占位符 + 长度 ≥ 24。
    """
    problems = []
    tok = (INTERNAL_TOKEN or "").strip()
    if not tok:
        problems.append("INTERNAL_TOKEN 为空：%s 缺失/未渲染，或环境变量未注入；"
                        "此状态下 Portal 代理的所有任务都会被编排器 401" % ENV_FILE)
    elif tok.startswith("<") or "change_me" in tok.lower():
        problems.append("INTERNAL_TOKEN 仍是占位符（prepare_components.sh 未执行或 sed 未生效）")
    elif len(tok) < 24:
        problems.append("INTERNAL_TOKEN 长度 %d < 24，属弱令牌" % len(tok))

    try:
        p = int(PORT)
        if not 1 <= p <= 65535:
            problems.append("PORT=%s 超出 1-65535" % PORT)
    except (TypeError, ValueError):
        problems.append("PORT=%r 不是整数" % PORT)

    if problems:
        print("[配置守卫] portal 拒绝启动（exit %d）：" % EX_CONFIG, file=sys.stderr)
        for x in problems:
            print("  - " + x, file=sys.stderr)
        raise SystemExit(EX_CONFIG)
    print("[配置守卫] portal 通过（INTERNAL_TOKEN=***, PORT=%d, BIND=%s）" % (PORT, BIND))


def _rec_heal_bg():
    """4.2c-3：录制进程中门户重启会把 api_base 留在通道地址上（finally 不执行），
    启动时自检并恢复，避免整个平台推理断在上游 404。"""
    try:
        r = _rec.heal_channel(log=lambda m: print("[rec-heal] " + str(m), flush=True))
        if r.get("healed"):
            print("[rec-heal] 已恢复真实通道 -> %s" % r.get("yaml_base"), flush=True)
        elif r.get("flag_fixed"):
            print("[rec-heal] 通道标记已修正为 real", flush=True)
        elif not r.get("ok"):
            print("[rec-heal] 跳过：%s" % (r.get("error") or r.get("skipped")), flush=True)
    except Exception as e:
        print("[rec-heal] 异常：%s" % str(e)[:160], flush=True)


def main():
    _config_guard()
    threading.Thread(target=_rec_heal_bg, daemon=True).start()
    threading.Thread(target=_run_lf_proxy, daemon=True).start()
    threading.Thread(target=_run_gf_proxy, daemon=True).start()
    threading.Thread(target=_run_lt_proxy, daemon=True).start()
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    print("AgentStackDyno Portal 已启动: http://0.0.0.0:%d" % PORT)
    print("Langfuse SSO 入口: http://%s:8200/lf-autologin -> %s" % (SELF_IP, LF_PUBLIC))
    print("Grafana SSO 入口: %s (auth.proxy 免登录)" % GF_PUBLIC)
    print("LiteLLM SSO 入口: %s/lt-autologin" % LT_PUBLIC)
    print("测试中心: http://%s:8200/testcenter (v0.11 测试向导) + /testsets (测试集管理: CRUD/导入导出/单题试跑)" % SELF_IP)
    srv.serve_forever()


if __name__ == "__main__":
    main()
