#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TB2 通道控制台（:8301，4.2c / v4.2）

TB2 权威测试集通道的配置界面化：通道参数（任务体目录/uv/判分轮询等）在线
查看与保存 → 单题 oracle / agent 试跑（实时日志）→ 保留集门禁一键核对 →
基线人工确认刷新（机器起草、人拍板，判据/基线不自动落盘是硬约束）。

仅用 Python3 标准库，零第三方依赖；与 Portal「部署与运维」页外跳入口
（/api/tb2 探活）对接。TB2 资产（任务体 / uv 二进制）为构建机本地状态，
不随部署载荷走——本控制台在未装配资产的机器上只读展示、不可执行。

用法：python3 tb2/console.py  （建议 systemd 常驻：deploy/systemd/agent-tb2console.service）
"""
import glob
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tb2 import channel  # noqa: E402
from tb2 import matrix as _mx  # noqa: E402  (v4.2 质量×性能矩阵)
from tb2 import llm_channel as _lc  # noqa: E402  (v4.2 LLM 通道三态)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORT_DIR = os.path.join(REPO, "tasks", "reports")
BASELINE = os.path.join(REPORT_DIR, "baseline_tb2.json")
LOG_PATH = "/tmp/agentstack_tb2_console.log"
PORT = int(os.environ.get("TB2_CONSOLE_PORT", "8301"))
# 版本号不再硬编码（曾长期停留 v4.2 造成显示漂移）。
# 对外一律报 release/VERSION 的实际值；_version() 缺失时回落 VERSION_FALLBACK。
VERSION_FALLBACK = "v4.2"

STATE = {"proc": None, "label": "", "started": 0.0, "returncode": None}
_LOCK = threading.RLock()  # 非重入死锁根修——start_run/start_bench 持锁内调 bench_running()（内部再抢锁），Lock 会永久死锁（20261103 事故）
_GATE_LAST = {"ts": 0.0, "output": ""}

# ---------------- 环境判别 ----------------


def _version():
    try:
        with open(os.path.join(REPO, "release", "VERSION"), encoding="utf-8") as f:
            return f.read().strip() or "dev"
    except Exception:
        return "dev"


def _env_probe():
    cfg = channel.load()
    tasks_dir = cfg.get("tasks_dir", "")
    uvbin = cfg.get("uvbin", "")
    n_tasks = 0
    if tasks_dir and os.path.isdir(tasks_dir):
        n_tasks = len([d for d in os.listdir(tasks_dir)
                       if os.path.exists(os.path.join(tasks_dir, d, "task.toml"))])
    docker = False
    try:
        docker = subprocess.run(["docker", "version", "--format", "ok"],
                                capture_output=True, text=True, timeout=8
                                ).returncode == 0
    except Exception:
        pass
    return {"docker": docker,
            "tasks_dir": bool(tasks_dir and os.path.isdir(tasks_dir)),
            "task_count": n_tasks,
            "uvbin": bool(uvbin and os.path.isdir(uvbin)),
            "baseline": os.path.exists(BASELINE)}


def _selection():
    p = os.path.join(REPO, "tb2", "selection.json")
    try:
        d = json.load(open(p, encoding="utf-8"))
    except Exception:
        return {"tier1_offline": [], "tier2_restricted_net": [], "excluded": {}}
    return d


def _reports():
    """tb2_<task>_<YYYYMMDD_HHMMSS>.json → 每个 (task, mode) 取文件名时间戳最新。"""
    out = {}
    for p in glob.glob(os.path.join(REPORT_DIR, "tb2_*_*.json")):
        b = os.path.basename(p)
        m = re.match(r"^tb2_(.+)_(\d{8}_\d{6})\.json$", b)
        if not m:
            continue
        task, ts = m.group(1), m.group(2)
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        mode = d.get("mode")
        if not mode:
            continue
        key = (task, mode)
        cur = out.get(key)
        if cur is None or ts > cur["ts"]:
            out[key] = {"ts": ts, "reward": str(d.get("reward")),
                        "wall": d.get("wall"), "error": (d.get("error") or "")[:120],
                        "file": b}
    fin = {}
    for (task, mode), v in out.items():
        fin.setdefault(task, {})[mode] = v
    return fin


def _baseline_summary():
    if not os.path.exists(BASELINE):
        return {"exists": False}
    try:
        b = json.load(open(BASELINE, encoding="utf-8"))
    except Exception:
        return {"exists": False, "broken": True}
    return {"exists": True,
            "note": b.get("note", ""),
            "oracle": b.get("oracle", {}),
            "agent": b.get("agent", {}),
            "oracle_anchors": len([1 for v in b.get("oracle", {}).values() if v == "1"]),
            "agent_anchors": len([1 for v in b.get("agent", {}).values() if v == "1"])}


# ---------------- LLM 通道（v4.2 回放基准：real/record/replay） ----------------

_CH = {"status": "idle", "log": [], "result": None, "started": 0.0}


def _ch_log(m):
    _CH["log"].append("%s %s" % (time.strftime("%H:%M:%S"), m))
    del _CH["log"][:-60]


def chan_state():
    """通道状态（llm_channel.state_full）+ 切换作业状态。"""
    try:
        st = _lc.state_full()
    except Exception as e:
        st = {"ok": False, "error": str(e)[:120], "channel": "real"}
    return {"llm_channel": st, "job": dict(_CH)}


def chan_switch(channel, label, confirm):
    """切换通道（后台线程：改 yaml api_base + 重启 litellm 热身约 40s）。"""
    if confirm is not True:
        return False, "LLM 通道切换必须显式确认（confirm=true）"
    if channel not in ("real", "record", "replay"):
        return False, "channel 只支持 real | record | replay"
    with _LOCK:
        if _CH["status"] == "running":
            return False, "已有通道切换在执行"
        if running():
            return False, "有试跑在执行（%s），稍后再试" % STATE["label"]
        _CH.update({"status": "running", "log": [], "result": None,
                    "started": time.time()})

    def _worker():
        try:
            r = _lc.switch(channel, label=label or "tb2-manual", log=_ch_log)
            _CH.update({"status": "done", "result": r})
            _ch_log("完成")
        except Exception as e:
            _ch_log("切换失败：%s" % e)
            _CH.update({"status": "failed",
                        "result": {"ok": False, "error": str(e)[:200]}})
    threading.Thread(target=_worker, daemon=True).start()
    return True, {"started": channel}


def state():
    return {"ok": True, "version": _version(), "repo_version": _version(),
            "cfg": channel.load(), "fields": channel.FIELDS,
            "env": _env_probe(), "selection": _selection(),
            "baseline": _baseline_summary(), "reports": _reports(),
            "gate_last": _GATE_LAST,
            "running": running(), "label": STATE.get("label", ""),
            "returncode": STATE.get("returncode"),
            "llm_channel": chan_state()["llm_channel"]}


# ---------------- 执行 ----------------


def running():
    p = STATE.get("proc")
    return bool(p and p.poll() is None)


def _child_env(cfg):
    """控制台子进程 env：channel.json 优先（界面所见即所跑），其余继承本服务。"""
    env = dict(os.environ)
    env.update(channel.envmap(cfg))
    return env


def start_run(task, mode, cfg):
    with _LOCK:
        if running():
            return False, "已有任务在执行（%s）" % STATE["label"]
        if bench_running():
            return False, "bench 批次在执行（%s），先等它结束" % _BENCH["label"]
        if mode not in ("oracle", "agent"):
            return False, "mode 只支持 oracle / agent"
        tasks_dir = cfg.get("tasks_dir", "")
        task_dir = os.path.join(tasks_dir, task)
        if not os.path.exists(os.path.join(task_dir, "task.toml")):
            return False, "任务体不存在: %s（先在上方配置任务体目录）" % task_dir
        # v4.2：试跑按当前 LLM 通道执行（通道切换在「LLM 通道」卡完成）；
        # agent × 非 real 通道要求状态一致（yaml/recorder/mock 就位），否则拒绝。
        try:
            ch = _lc.conf_get("tb2_llm_channel", "real") or "real"
            if mode == "agent" and ch != "real":
                st = _lc.state_full()
                if not st["consistent"]:
                    return False, (
                        "LLM 通道 %s 状态不一致（yaml=%s / recorder_ok=%s / mock_ok=%s），"
                        "先在「LLM 通道」卡修复"
                        % (ch, st.get("yaml_base"),
                           (st.get("recorder") or {}).get("ok"),
                           (st.get("mock") or {}).get("ok")))
        except Exception as e:
            return False, "通道状态检查失败: %s" % str(e)[:150]
        run_ch = ch if mode == "agent" else "real"
        logf = open(LOG_PATH, "w")
        env = _child_env(cfg)
        proc = subprocess.Popen(
            [sys.executable, "-m", "tb2.run", "--task", task,
             "--tasks-dir", tasks_dir, "--mode", mode, "--llm-channel", run_ch],
            stdout=logf, stderr=subprocess.STDOUT, env=env,
            start_new_session=True, cwd=REPO)
        STATE.update({"proc": proc, "label": "%s / %s / ch=%s" % (task, mode, run_ch),
                      "started": time.time(), "returncode": None})
        return True, proc.pid


def log_tail(n=200):
    try:
        with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        return lines[-n:]
    except Exception:
        return []


def run_gate(mode, confirm):
    """mode=check：保留集门禁核对（同步，快）；mode=refresh：基线人工确认刷新。"""
    if running():
        return False, "有任务在执行（%s），稍后再试" % STATE["label"]
    if mode == "check":
        cmd = [sys.executable, "-m", "tb2.gate", "--baseline", BASELINE]
    elif mode == "refresh":
        # 人拍板硬约束：必须显式 confirm；产物=以现有最新报告重建基线
        if confirm is not True:
            return False, "基线刷新必须显式确认（人拍板）"
        cmd = [sys.executable, "-m", "tb2.gate", "--baseline", BASELINE,
               "--update-baseline", "--from-reports",
               "--note", "TB2 基线（控制台人工确认刷新 %s）"
                         % time.strftime("%Y-%m-%d %H:%M")]
    else:
        return False, "mode 只支持 check / refresh"
    try:
        r = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=120)
        out = ((r.stdout or "") + (r.stderr or "")).strip()
    except Exception as e:
        out = "执行失败: %s" % e
        r = None
    _GATE_LAST.update({"ts": time.time(), "output": out or "(无输出)"})
    return True, {"rc": None if r is None else r.returncode, "output": out}


BENCH_LOG = "/tmp/agentstack_tb2_bench.log"
_BENCH = {"proc": None, "label": "", "started": 0.0, "returncode": None}


def _bench_external():
    """场外 bench 进程检测（CLI 手跑 / console 重启前的作业）——只读，不接管。"""
    try:
        r = subprocess.run(["pgrep", "-f", "tb2[.]bench"],
                           capture_output=True, text=True, timeout=5)
        return r.returncode == 0 and bool(r.stdout.strip())
    except Exception:
        return False


def bench_running():
    with _LOCK:
        proc = _BENCH.get("proc")
        rc = proc.poll() if proc else None
        if proc and rc is not None and _BENCH.get("returncode") is None:
            _BENCH["returncode"] = rc
        if proc and rc is None:
            return True
    return _bench_external()   # 场外兜底（锁外，pgrep ~5ms）


def bench_batches(n=6):
    """最近 N 个批次报告摘要（tb2bench_<tag>.json，按 mtime 新→旧）。"""
    out = []
    for p in sorted(glob.glob(os.path.join(REPORT_DIR, "tb2bench_*.json")),
                    key=os.path.getmtime, reverse=True)[:n]:
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        med = d.get("medians") or {}
        line = "  ".join(
            "L%s:%s/min%s" % (k, (v or {}).get("throughput"),
                              ("⏸" if (v or {}).get("verdict")
                               and (v["verdict"] != "scaling") else ""))
            for k, v in sorted(med.items(), key=lambda x: int(x[0])))
        if not line:  # 旧格式（无 medians）：逐档位吞吐
            line = "  ".join("L%s:%s/min" % (lv.get("level"), lv.get("throughput"))
                             for lv in d.get("result") or [])
        out.append({"tag": d.get("batch"), "channel": d.get("channel", "replay"),
                    "node": d.get("node"), "levels": d.get("levels"),
                    "reps": d.get("reps"), "finished_at": d.get("finished_at"),
                    "summary": line})
    return out


def start_bench(form):
    with _LOCK:
        if bench_running():
            return False, "已有 bench 批次在执行（%s）" % _BENCH["label"]
        if running():
            return False, "试跑任务在执行（%s），先等它结束" % STATE["label"]
        levels = str(form.get("levels", "") or "").strip() or "1,2,4,8"
        if not re.match(r"^[0-9]+(,[0-9]+)*$", levels):
            return False, "levels 格式非法（应为逗号分隔整数）: %s" % levels
        try:
            reps = max(1, min(5, int(form.get("reps", 1) or 1)))
        except Exception:
            reps = 1
        ch = str(form.get("channel", "replay") or "replay")
        if ch not in ("replay", "real"):
            return False, "channel 只支持 replay / real"
        node = str(form.get("node", "") or "").strip() or "192.0.2.10"
        if not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", node):
            return False, "node IP 格式非法: %s" % node
        tag = "c%s" % time.strftime("%m%d_%H%M%S")
        cmd = [sys.executable, "-u", "-m", "tb2.bench", "--levels", levels,
               "--reps", str(reps), "--channel", ch, "--node", node,
               "--tag", tag]
        logf = open(BENCH_LOG, "w")
        proc = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT,
                                start_new_session=True, cwd=REPO)
        _BENCH.update({"proc": proc, "returncode": None,
                       "label": "bench L%s ×%d %s@%s" % (levels, reps, ch, node),
                       "started": time.time()})
        return True, {"pid": proc.pid, "tag": tag, "log": BENCH_LOG}


def bench_log_tail(n=60):
    try:
        with open(BENCH_LOG, encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()[-n:]
    except Exception:
        return []


def save_config(form):
    cfg = channel.load()
    for key, _env, _d, _desc in channel.FIELDS:
        if key in form:
            cfg[key] = str(form.get(key, "") or "").strip()
    data = channel.save(cfg)
    return True, data


# ---------------- 页面 ----------------

PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>TB2 通道控制台</title>
<style>
*{box-sizing:border-box}body{font-family:"Microsoft YaHei",system-ui,sans-serif;margin:0;background:#f4f6f9;color:#243244}
.wrap{max-width:980px;margin:0 auto;padding:28px 18px 60px}
h1{font-size:21px;margin:0 0 4px}h2{font-size:16px;margin:26px 0 10px}
.sub{color:#7a8699;font-size:13px}
.card{background:#fff;border:1px solid #e3e9f0;border-radius:10px;padding:18px 20px;margin-top:14px}
.badge{display:inline-block;padding:3px 12px;border-radius:20px;font-size:12.5px;font-weight:600}
.b-w{background:#e8f1ff;color:#1c6dd0}.b-ok{background:#e6f6ec;color:#1a7f37}.b-bad{background:#fdecec;color:#c0392b}
label{display:block;font-size:13px;color:#5a6b80;margin:12px 0 4px;font-weight:600}
input[type=text]{width:100%;padding:8px 10px;border:1px solid #ccd6e0;border-radius:7px;font-size:13.5px}
button{background:#1c6dd0;color:#fff;border:0;border-radius:8px;padding:7px 18px;font-size:13.5px;font-weight:600;cursor:pointer}
button:disabled{background:#a9bed6;cursor:not-allowed}
button.gray{background:#5a6b80}button.warn{background:#c0392b}
pre{background:#101826;color:#cde3ff;padding:14px;border-radius:8px;font-size:12px;line-height:1.55;max-height:420px;overflow:auto;white-space:pre-wrap}
table{border-collapse:collapse;width:100%;font-size:13px}
td,th{border:1px solid #e3e9f0;padding:6px 10px;text-align:left}
th{background:#f2f6fa;color:#5a6b80}
.ok{color:#1a7f37;font-weight:600}.bad{color:#c0392b;font-weight:600}.mut{color:#8a94a6}
.hint{font-size:12.5px;color:#8a94a6;margin-top:8px}
code{background:#eef2f7;padding:1px 6px;border-radius:4px;font-size:12.5px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:0 24px}
@media(max-width:760px){.grid2{grid-template-columns:1fr}}
</style></head><body><div class="wrap">
<h1>TB2 通道控制台 <span id="envBadge" class="badge b-w">检测中…</span></h1>
<div class="sub">TB2（terminal-bench-2，Apache-2.0）权威测试集通道 · 通道配置 · 试跑 · 保留集门禁 ｜ 控制台 <span id="ver">…</span> · 发行 <span id="rver">…</span></div>

<div class="card">
<h2 style="margin-top:0">通道配置</h2>
<div class="grid2" id="cfgForm"></div>
<button id="cfgBtn" onclick="saveCfg()">保存配置</button>
<span id="cfgMsg" class="hint"></span>
<div class="hint">配置落盘 <code>tb2/channel.json</code>（不随部署载荷走）；控制台拉起的子进程以本配置为准（界面所见即所跑），CLI 直接调用 <code>tb2.run</code> 时环境变量优先。</div>
</div>

<div class="card">
<h2 style="margin-top:0">LLM 通道（v4.2 回放基准）</h2>
<div id="chBox" class="hint">…</div>
<button onclick="swch('real')">切回 real（真实 vLLM）</button>
<button class="gray" onclick="swch('record')">录制 record</button>
<button class="gray" onclick="swch('replay')">回放 replay</button>
<div class="hint">切换将重启 agent-litellm（约 40s 网关中断）；record=经 recorder(:9302) 旁录 fixture，replay=mock_server(:9301) 按 fixture 确定性回放。fixture 落 <code>mock/fixtures_tb2/</code>；agent 试跑按当前通道执行，replay 态 miss&gt;0 即 INVALID。批量建基准（录+放+门禁+manifest 固化）用 <code>python3 -m tb2.record_all</code>。</div>
<pre id="chOut" style="display:none"></pre>
</div>

<div class="card">
<h2 style="margin-top:0">保留集门禁与基线</h2>
<div id="baseBox" class="hint">…</div>
<button onclick="gate('check')">门禁核对（check）</button>
<button class="warn" onclick="gate('refresh')">以最新报告刷新基线</button>
<span class="hint">刷新 = 机器起草、人拍板：点击后需在确认框再次确认；基线锚点（reward=1）作为后续回归的不回退下界。</span>
<pre id="gateOut" style="display:none"></pre>
</div>

<div class="card">
<h2 style="margin-top:0">并发基准（TB2 bench）</h2>
<div id="benchBox" class="hint">…</div>
<div class="grid2" id="benchForm">
  <div><label>档位 levels</label><input type="text" id="b_levels" value="1,2,4,8" placeholder="逗号分隔并发档位"></div>
  <div><label>重复次数 reps</label><input type="text" id="b_reps" value="1" placeholder="每档位重复 N 次取中位数（1-5）"></div>
  <div><label>通道 channel</label><input type="text" id="b_channel" value="replay" placeholder="replay=回放（默认）/ real=真跑对照"></div>
  <div><label>节点 node</label><input type="text" id="b_node" value="192.0.2.10" placeholder="沙箱节点 IP（远端需先分发镜像）"></div>
</div>
<button onclick="startBench()">启动 bench 批次</button>
<span id="benchMsg" class="hint"></span>
<div class="hint">flock 单飞；replay 批次整场占用网关（约 8min×档位×reps），real 对照 L1 约 50min。批次报告落 <code>tasks/reports/tb2bench_&lt;tag&gt;.json</code>，⏸ = 平台期判定触发。</div>
</div>

<div class="card">
<h2 style="margin-top:0">tier1 保留集任务</h2>
<div id="taskBox">…</div>
</div>

<div class="card">
<h2 style="margin-top:0">执行日志 <span id="runState"></span></h2>
<pre id="log">…</pre>
</div>

<div class="card">
<h2 style="margin-top:0">说明</h2>
<div class="hint" style="font-size:13px;color:#5a6b80">
· oracle = 参考解自检（管线维护者用）；agent = 经编排器提交真任务（需真实推理窗口）。<br>
· TB2 资产（任务体 / uv 二进制）是构建机本地状态，不随部署载荷走；未装配的机器本页只读。<br>
· 报告落 <code>tasks/reports/tb2_&lt;task&gt;_&lt;时间戳&gt;.json</code>；门禁基线 <code>tasks/reports/baseline_tb2.json</code>。<br>
· tier2（受限网）与排除项见任务表下方登记，不入保留集门禁。
</div></div>
</div>
<script>
let S=null;
async function j(u,o){const r=await fetch(u,o);return r.json()}
function esc(s){return String(s==null?'':s).replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))}
function badge(cond,y,n,b){return '<span class="badge '+(cond?'b-ok':'b-bad')+'">'+(cond?y:n)+'</span>'+(b?' <span class="mut">'+b+'</span>':'')}
function render(){
  const e=S.env||{};
  const eb=document.getElementById('envBadge');
  if(e.docker&&e.tasks_dir){eb.textContent='通道就绪 · '+e.task_count+' 题';eb.className='badge b-ok'}
  else{eb.textContent='通道未就绪（docker:'+e.docker+' 任务体:'+e.tasks_dir+'）';eb.className='badge b-bad'}
  document.getElementById('ver').textContent=S.version||'?';
  document.getElementById('rver').textContent=S.repo_version||'?';
  // 配置表单
  const cf=document.getElementById('cfgForm');
  if(!cf.dataset.built){
    cf.innerHTML=(S.fields||[]).map(f=>
      '<div><label>'+f[0]+' <span class="mut">('+f[1]+')</span></label>'+
      '<input type="text" id="cfg_'+f[0]+'" value="'+esc(S.cfg[f[0]])+'" placeholder="默认: '+esc(f[2])+'">'+
      '<div class="hint">'+esc(f[3])+'</div></div>').join('');
    cf.dataset.built=1;
  }
  // 基线
  const b=S.baseline||{};
  let bh;
  if(!b.exists) bh=badge(false,'','基线缺失')+ ' <span class="mut">基线缺失，锚定检查将跳过（本机本地状态）</span>';
  else bh=badge(true,'基线在场','基线在场')+' <span class="mut">oracle 锚点 '+b.oracle_anchors+' · agent 锚点 '+b.agent_anchors+'</span>';
  document.getElementById('baseBox').innerHTML=bh+'<div class="mut" style="margin-top:6px">'+esc(b.note||'')+'</div>';
  // 任务表
  const t1=S.selection.tier1_offline||[];const rep=S.reports||{};
  let h='<table><tr><th>任务</th><th>难度/类别</th><th>oracle 最近</th><th>agent 最近</th><th>操作</th></tr>';
  for(const t of t1){
    const name=t.task;const ro=(rep[name]||{}).oracle;const ra=(rep[name]||{}).agent;
    const fo=x=>x?(x.reward==='1'?'<span class="ok">PASS '+x.wall+'s</span>':'<span class="bad">FAIL</span>')+' <span class="mut">'+x.ts+'</span>':'<span class="mut">—</span>';
    h+='<tr><td><b>'+esc(name)+'</b></td><td>'+esc(t.difficulty)+' / '+esc(t.category)+'</td><td>'+fo(ro)+'</td><td>'+fo(ra)+'</td>'+
       '<td><button onclick="run(\\''+name+'\\',\\'oracle\\')">oracle</button> <button class="gray" onclick="run(\\''+name+'\\',\\'agent\\')">agent</button></td></tr>';
  }
  h+='</table>';
  const t2=S.selection.tier2_restricted_net||[];
  if(t2.length)h+='<div class="hint">tier2（受限网，登记不入门禁）：'+t2.map(esc).join(' · ')+'</div>';
  const ex=S.selection.excluded||{};
  for(const k of Object.keys(ex))h+='<div class="hint">排除 · '+esc(k)+'：'+esc(ex[k])+'</div>';
  document.getElementById('taskBox').innerHTML=h;
  renderCh();
  // 运行态
  const rs=document.getElementById('runState');
  rs.innerHTML=S.running?'<span class="badge b-w">执行中 '+esc(S.label)+'</span>'
    :(S.returncode==null?'':(S.returncode===0?'<span class="badge b-ok">上次完成</span>':'<span class="badge b-bad">上次退出码 '+S.returncode+'</span>'));
  for(const bt of document.querySelectorAll('#taskBox button'))bt.disabled=!!S.running;
}
async function refresh(){try{const x=await j('/api/state');if(!x.ok)throw 0;S=x;render();
  if(!S.running&&S.returncode!=null){const l=await j('/api/log');document.getElementById('log').textContent=(l.lines||[]).join('\\n')||'…'}}catch(e){}}
async function run(task,mode){
  if(!confirm('试跑 '+task+'（'+mode+'）？oracle 通常 10-700s，agent 依赖真实推理窗口。'))return;
  const x=await j('/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({task:task,mode:mode})});
  if(!x.ok){alert(x.error||'启动失败');return}
  poll();
}
function renderCh(){
  const c=(S||{}).llm_channel||{};const el=document.getElementById('chBox');if(!c.ok){el.textContent='通道状态不可用（'+(c.error||'?')+'）';return}
  const nm={real:'real（真实 vLLM）',record:'record（录制旁录）',replay:'replay（mock 回放）'}[c.channel]||c.channel;
  const rec=c.recorder||{},mk=c.mock||{};
  el.innerHTML='当前通道：<span class="badge b-w">'+esc(nm)+'</span> '+
    badge(!!c.consistent,'状态一致','状态不一致')+' '+badge(!!c.litellm_up,'网关在线','网关离线')+
    '<div class="mut" style="margin-top:6px">yaml_base: '+esc(c.yaml_base||'—')+' ｜ real_base: '+esc(c.real_base||'未登记')+
    ' ｜ recorder: '+(rec.ok?('ok · '+esc(String(rec.records||0))+' 条 · label='+esc(rec.label||'—')):'停')+
    ' ｜ mock: '+(mk.ok?('ok · fixtures='+esc(String(mk.fixtures||0))+' · miss='+esc(String(mk.miss||0))):'停')+'</div>';
}
async function swch(ch){
  let label='tb2-manual';
  if(ch==='record'){const v=prompt('录制会话 label（惯例 tb2-<task>）：','tb2-manual');if(v===null)return;label=v.trim()||'tb2-manual';}
  if(!confirm('切换 LLM 通道到 '+ch+'？将重启 agent-litellm（约 40s 网关中断）。'))return;
  const x=await j('/channel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({channel:ch,label:label,confirm:true})});
  if(!x.ok){alert(x.error||'切换启动失败');return}
  const g=document.getElementById('chOut');g.style.display='';
  for(;;){const y=await j('/api/channel');const job=y.job||{};
    g.textContent=(job.log||[]).join('\\n')||'…';
    if(job.status!=='running')break;
    await new Promise(r=>setTimeout(r,2000));}
  refresh();
}
async function loadBench(){
  try{
    const x=await j('/api/bench');if(!x.ok)return;
    const job=x.job||{};const el=document.getElementById('benchBox');
    let h='';
    if(job.running)h+='<span class="badge b-w">bench 执行中 '+esc(job.label)+'</span> ';
    else if(job.returncode!=null)h+=(job.returncode===0?'<span class="badge b-ok">上次批次完成</span>':'<span class="badge b-bad">上次退出码 '+job.returncode+'</span>')+' ';
    else h+='<span class="badge b-ok">bench 空闲</span> ';
    h+='<span class="mut">最近批次：</span>';
    el.innerHTML=h+'<div style="margin-top:6px"><table><tr><th>批次</th><th>通道/节点</th><th>各档位吞吐（中位数）</th><th>完成时间</th></tr>'+
      (x.batches||[]).map(b=>'<tr><td><b>'+esc(b.tag)+'</b> <span class="mut">×'+esc(b.reps)+'</span></td>'+
        '<td>'+esc(b.channel)+'@'+esc(b.node||'—')+'</td><td>'+esc(b.summary||'—')+'</td>'+
        '<td class="mut">'+esc((b.finished_at||'').replace('T',' ').replace('Z',''))+'</td></tr>').join('')+'</table></div>'+
      '<pre id="benchLog" style="margin-top:6px;max-height:180px;overflow:auto">'+(esc((x.log||[]).join('\\n'))||'（暂无日志）')+'</pre>';
    for(const id of ['b_levels','b_reps','b_channel','b_node'])
      document.getElementById(id).disabled=!!job.running;
  }catch(e){}
}
async function startBench(){
  const p={levels:document.getElementById('b_levels').value,
           reps:document.getElementById('b_reps').value,
           channel:document.getElementById('b_channel').value,
           node:document.getElementById('b_node').value};
  if(!confirm('启动 bench 批次 L'+p.levels+' ×'+p.reps+' '+p.channel+'@'+p.node+'？\\n整场将占用网关与 docker，试跑/录制/切换期间互斥。'))return;
  const x=await j('/bench',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(p)});
  document.getElementById('benchMsg').textContent=x.ok?('已启动（tag='+esc(x.result.tag)+'，日志 '+esc(x.result.log)+'）'):(x.error||'启动失败');
  loadBench();
}
async function saveCfg(){
  const p={};for(const f of (S.fields||[]))p[f[0]]=document.getElementById('cfg_'+f[0]).value;
  const x=await j('/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(p)});
  document.getElementById('cfgMsg').textContent=x.ok?'已保存 '+new Date().toLocaleTimeString():(x.error||'保存失败');
  refresh();
}
async function gate(mode){
  if(mode==='refresh'&&!confirm('以现有最新报告刷新基线？\\n这是「人拍板」动作：基线锚点将作为后续回归的不回退下界。'))return;
  const x=await j('/gate',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode:mode,confirm:mode==='refresh'})});
  const g=document.getElementById('gateOut');g.style.display='';
  g.textContent=x.ok?(x.result.output||'(无输出)'):(x.error||'失败');
  refresh();
}
let polling=false;
async function poll(){
  if(polling)return;polling=true;
  try{
    for(;;){
      const x=await j('/api/state');if(x.ok){S=x;render()}
      const l=await j('/api/log');
      document.getElementById('log').textContent=(l.lines||[]).join('\\n')||'…';
      if(!x.running){polling=false;break}
      await new Promise(r=>setTimeout(r,2500));
    }
    refresh();
  }catch(e){polling=false}
}
refresh();setInterval(refresh,8000);loadBench();setInterval(loadBench,5000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        p = urllib.parse.urlsplit(self.path).path
        if p == "/api/state":
            with _LOCK:
                proc = STATE.get("proc")
                rc = proc.poll() if proc else None
                if proc and rc is not None and STATE.get("returncode") is None:
                    STATE["returncode"] = rc
            self._send(200, json.dumps(state(), ensure_ascii=False))
        elif p == "/api/env":
            # Portal /api/tb2 探活同源代理的靶点（与部署向导 /api/env 同形）
            e = _env_probe()
            self._send(200, json.dumps(
                {"ok": True, "version": _version(),
                 "env": {"ready": bool(e["docker"] and e["tasks_dir"]),
                         "task_count": e["task_count"],
                         "baseline": e["baseline"],
                         "oracle_anchors": _baseline_summary().get("oracle_anchors", 0)}},
                ensure_ascii=False))
        elif p == "/api/matrix":
            # v4.2：质量×性能矩阵（TB2 报告 × LiteLLM SpendLogs 时间窗 join，60s 缓存）
            self._send(200, json.dumps(_mx.cached(), ensure_ascii=False))
        elif p == "/api/channel":
            self._send(200, json.dumps(chan_state(), ensure_ascii=False))
        elif p == "/api/bench":
            _br = bench_running()      # 先收敛 returncode（内部持锁），再短锁读
            with _LOCK:
                job = {"running": _br, "label": _BENCH["label"],
                       "returncode": _BENCH.get("returncode")}
            self._send(200, json.dumps(
                {"ok": True, "job": job, "batches": bench_batches(),
                 "log": bench_log_tail()}, ensure_ascii=False))
        elif p == "/api/log":
            self._send(200, json.dumps({"running": running(), "lines": log_tail()},
                                       ensure_ascii=False))
        elif p == "/":
            self._send(200, PAGE, "text/html; charset=utf-8")
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        p = urllib.parse.urlsplit(self.path).path
        body = self._body()
        try:
            if p == "/run":
                ok, msg = start_run(str(body.get("task", "")),
                                    str(body.get("mode", "")), channel.load())
                self._send(200, json.dumps({"ok": ok, "error": None if ok else str(msg)},
                                           ensure_ascii=False))
            elif p == "/channel":
                ok2, res2 = chan_switch(str(body.get("channel", "")),
                                        str(body.get("label", "tb2-manual")),
                                        body.get("confirm") is True)
                self._send(200, json.dumps({"ok": ok2, "error": None if ok2 else str(res2),
                                            "result": res2 if ok2 else None},
                                           ensure_ascii=False))
            elif p == "/gate":
                ok, res = run_gate(str(body.get("mode", "")), body.get("confirm") is True)
                self._send(200, json.dumps({"ok": ok, "error": None if ok else str(res),
                                            "result": res if ok else None},
                                           ensure_ascii=False))
            elif p == "/bench":
                ok, res = start_bench(body)
                self._send(200, json.dumps({"ok": ok, "error": None if ok else str(res),
                                            "result": res if ok else None},
                                           ensure_ascii=False))
            elif p == "/config":
                ok, res = save_config(body)
                self._send(200, json.dumps({"ok": ok, "cfg": res if ok else None,
                                            "error": None if ok else str(res)},
                                           ensure_ascii=False))
            else:
                self._send(404, json.dumps({"error": "not found"}))
        except Exception as e:
            self._send(200, json.dumps({"ok": False, "error": str(e)[:200]},
                                       ensure_ascii=False))

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print("[tb2-console] TB2 通道控制台 :%d  repo=%s" % (PORT, REPO))
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
