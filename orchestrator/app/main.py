"""FastAPI 入口：/task 接收任务，LangGraph 驱动执行，返回全过程消息（v2.6：消息附带 node_sec 计时）

v3.5-T-MT（2026-09-29）：多轮会话支持（方案B = Redis 会话历史显式注入）。
确诊结论：graph.compile() 无 checkpointer + thread_id 每请求随机 + messages 只传当前
query，第二轮对话完全不知第一轮存在。修复：TaskIn 新增可选 session_id——非空时从
数据节点 Redis 读会话历史注入本轮输入、回答后写回（RPUSH+LTRIM+TTL）；为空时行为与旧版
完全一致（taskrun/九宫格单发口径不受影响）。Redis 异常时自动降级为单轮，不阻塞任务。
"""
import os, sys, uuid, json, re
from dotenv import load_dotenv

# v4.1：.env 位置可由 ORCH_ENV_FILE 覆盖（测试网络/开发机路径与部署载荷不同）
load_dotenv(os.environ.get("ORCH_ENV_FILE") or "/opt/agentstack/orchestrator/.env")

# v4.1：启动守卫**必须**早于 `import graph`——graph.py 在模块级构造 llm、
# 读取 SKILL_PG_DSN，缺配置要在那里拿到明确报错，而不是 KeyError 或弱口令兜底。
# 失败以 78 (EX_CONFIG) 退出；systemd 侧声明 RestartPreventExitStatus=78，
# 避免"配置错 → 崩溃 → 无限重启 → journal 刷满"。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config_guard import enforce as _enforce_config, cfg  # noqa: E402

_enforce_config("orchestrator")

import redis
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse

# v3.7：内部令牌（Portal/taskrun 同机通道凭据）。v4.1 起由守卫保证非空且非弱令牌。
_INTERNAL_TOKEN = cfg.require("INTERNAL_TOKEN")
from pydantic import BaseModel
from langfuse.langchain import CallbackHandler
from graph import graph, _CTX_USER
app = FastAPI(title="agent-orchestrator")

# ---- v3.5-T-MT：Redis 会话历史（数据面，与编排器进程解耦）----
_r = redis.Redis.from_url(
    cfg.get("REDIS_URL", "redis://192.0.2.11:6379/0"),
    decode_responses=True, socket_timeout=3, socket_connect_timeout=3)
_MT_INJECT_N = 20      # 每轮注入最近 20 条（约 10 轮）历史
_MT_KEEP_N = 40        # 每会话最多保留 40 条（20 轮）
_MT_TTL = 86400        # 会话 24h 过期

def _load_history(uid: str, sid: str):
    """v3.7：读会话历史（键含用户域 mt:sess:{uid}:{sid}）；Redis 异常时降级为单轮。"""
    try:
        raw = _r.lrange(f"mt:sess:{uid}:{sid}", -_MT_INJECT_N, -1)
        return [(h["role"], h["content"]) for h in (json.loads(x) for x in raw)]
    except Exception:
        return []

def _save_history(uid: str, sid: str, query: str, answer: str):
    """追加本轮 (query, answer) 并裁剪+续期；写失败静默（历史丢一轮可接受）。"""
    try:
        key = f"mt:sess:{uid}:{sid}"
        _r.rpush(key,
                 json.dumps({"role": "user", "content": query}, ensure_ascii=False),
                 json.dumps({"role": "ai", "content": answer}, ensure_ascii=False))
        _r.ltrim(key, -_MT_KEEP_N, -1)
        _r.expire(key, _MT_TTL)
    except Exception:
        pass

# v2.5：剥离推理模型的思考标签。your-model-name 的 API 不剥离 <think> 块，
# 思考内容会泄漏到"决策"步骤与最终回答中（2026-09-23 实测）。仅在返回出口处理，
# Langfuse trace 仍记录模型原始输出，不丢观测信息。
_THINK_PAIRED = re.compile(r"<think>.*?</think>", re.S)
_THINK_TAG = re.compile(r"</?think>")

def _strip_think(s: str) -> str:
    s = _THINK_PAIRED.sub("", s)
    s = _THINK_TAG.sub("", s)
    return s.strip()

class TaskIn(BaseModel):
    query: str
    user_id: str = "default"
    session_id: str = ""   # v3.5-T-MT：多轮会话标识；空 = 单发（历史不注入不写回）

@app.post("/task")
def run_task(t: TaskIn, request: Request):
    # v3.7：内部令牌校验（Portal/taskrun 同机通道；浏览器身份由 Portal 注入）
    if not _INTERNAL_TOKEN or request.headers.get("X-Internal-Token", "") != _INTERNAL_TOKEN:
        raise HTTPException(status_code=401, detail="unauthorized: missing internal token")
    uid = t.user_id or "default"
    _CTX_USER.set(uid)   # v3.7：工具文件读写按用户子树隔离
    history = _load_history(uid, t.session_id) if t.session_id else []
    # v4.2：trace session 精确归因——Langfuse trace.session_id 与 thread_id 全等，
    # TB2 报告的 orch_thread_id 可直接 join（原 CallbackHandler() 裸构造导致
    # session_id 全空，1711 条 trace 无法按会话归因，只能靠时间窗近似）。
    # langfuse v4 SDK：LangchainCallbackHandler 从 run metadata 的
    # langfuse_session_id 键读取 session（CallbackHandler.py:496-499）。
    tid = f"{t.user_id}-{uuid.uuid4().hex[:8]}"
    cfg = {
        "configurable": {"thread_id": tid},
        "metadata": {"langfuse_session_id": tid},
        "callbacks": [CallbackHandler()],
    }
    result = graph.invoke({"messages": history + [("user", t.query)]}, cfg)
    return _finish_payload(result, t, uid, history, cfg)


def _finish_payload(result, t, uid, history, cfg):
    """v3.8：从 graph 最终状态构造 /task 响应（/task 与 /task/stream 复用）。"""
    # v3.5-T-MT：注入历史前缀时只返回本轮新增消息（剥掉前缀），响应结构与单发一致
    new_messages = result["messages"][len(history):]
    # v2.0：补充 name 字段——ToolMessage 携带工具名，供聊天页步骤条展示
    # v2.5：AI 消息内容剥离 <think> 块；剥离后为空（整段都是思考）时给出占位说明
    # v2.6：透出 additional_kwargs.node_sec（plan/answer 节点耗时、execute 单工具耗时）
    msgs = []
    for m in new_messages:
        raw = str(m.content)
        content = _strip_think(raw) if m.type == "ai" else raw
        if not content and raw.strip():
            content = "（该段仅包含模型内部思考过程，已按规范过滤）"
        node_sec = (m.additional_kwargs or {}).get("node_sec")
        msgs.append({"type": m.type, "content": content,
                     "name": getattr(m, "name", "") or "",
                     "node_sec": node_sec})
    # v2.3：skill 命中时在最前面追加一条 skill 事件，供聊天页步骤条展示"Skill ·"
    skill_meta = result.get("skill_meta") or "none"
    if skill_meta != "none":
        info = json.loads(skill_meta)
        skill_event = {"type": "skill", "name": info["name"],
                       "content": f"技能命中：{info['name']}（语义相似度 {info['sim']}），已注入执行指引"}
        msgs = [skill_event] + msgs
    # v3.5-T-MT：本轮最终 AI 回答写回会话历史（取剥离 think 后最后一条非空 ai 消息）
    if t.session_id:
        final_ai = ""
        for m in reversed(result["messages"]):
            if m.type == "ai":
                c = _strip_think(str(m.content))
                if c.strip():
                    final_ai = c
                    break
        if final_ai:
            _save_history(uid, t.session_id, t.query, final_ai)
    return {"thread_id": cfg["configurable"]["thread_id"], "messages": msgs}


class _ThinkScrubber:
    """v3.8：token 流中逐段剥离 <think>…</think>（保留未定界的尾部防标签截断）。"""

    def __init__(self):
        self.buf = ""
        self.in_think = False

    @staticmethod
    def _partial(buf, tag):
        for k in range(min(len(tag) - 1, len(buf)), 0, -1):
            if buf.endswith(tag[:k]):
                return k
        return 0

    def feed(self, txt):
        self.buf += txt
        out = ""
        while True:
            if self.in_think:
                i = self.buf.find("</think>")
                if i >= 0:
                    self.buf = self.buf[i + 8:]
                    self.in_think = False
                    continue
                keep = self._partial(self.buf, "</think>")
                out, self.buf = self.buf[:len(self.buf) - keep], self.buf[len(self.buf) - keep:]
                break
            i = self.buf.find("<think>")
            if i >= 0:
                out += self.buf[:i]
                self.buf = self.buf[i + 7:]
                self.in_think = True
                continue
            keep = self._partial(self.buf, "<think>")
            if keep:
                out, self.buf = self.buf[:len(self.buf) - keep], self.buf[len(self.buf) - keep:]
            else:
                out, self.buf = self.buf, ""
            break
        return out

    def flush(self):
        r = self.buf
        self.buf = ""
        return r


@app.post("/task/stream")
def run_task_stream(t: TaskIn, request: Request):
    """v3.8：SSE 流式对话——AI token 增量下发，事件：start/delta/done/error。"""
    if not _INTERNAL_TOKEN or request.headers.get("X-Internal-Token", "") != _INTERNAL_TOKEN:
        raise HTTPException(status_code=401, detail="unauthorized: missing internal token")
    uid = t.user_id or "default"
    history = _load_history(uid, t.session_id) if t.session_id else []
    # v4.2：trace session 精确归因——Langfuse trace.session_id 与 thread_id 全等，
    # TB2 报告的 orch_thread_id 可直接 join（原 CallbackHandler() 裸构造导致
    # session_id 全空，1711 条 trace 无法按会话归因，只能靠时间窗近似）。
    # langfuse v4 SDK：LangchainCallbackHandler 从 run metadata 的
    # langfuse_session_id 键读取 session（CallbackHandler.py:496-499）。
    tid = f"{t.user_id}-{uuid.uuid4().hex[:8]}"
    cfg = {
        "configurable": {"thread_id": tid},
        "metadata": {"langfuse_session_id": tid},
        "callbacks": [CallbackHandler()],
    }

    def gen():
        # v3.8：ContextVar 不能跨 StreamingResponse 的多次 next() 存续（anyio 每次恢复
        # 都拷贝主上下文）——graph.stream 固定在专用 worker 线程内执行，_CTX_USER 全程有效，
        # 事件经队列传给生成器。修产物落 u_default 的问题。
        import queue as _q
        import threading as _th
        q = _q.Queue()
        _DONE = object()

        def worker():
            _CTX_USER.set(uid)
            try:
                final_state = None
                for mode, chunk in graph.stream({"messages": history + [("user", t.query)]}, cfg,
                                                stream_mode=["messages", "values"]):
                    if mode == "messages":
                        msg = chunk[0] if isinstance(chunk, tuple) else chunk
                        if getattr(msg, "type", "") == "AIMessageChunk" \
                                and not getattr(msg, "tool_call_chunks", None):
                            txt = str(msg.content or "")
                            if txt:
                                q.put(("delta", txt))
                    else:
                        final_state = chunk
                q.put(("final", final_state))
            except Exception as ex:
                q.put(("error", str(ex)[:300]))
            finally:
                q.put(_DONE)

        _th.Thread(target=worker, daemon=True).start()
        try:
            yield "data: %s\n\n" % json.dumps({"type": "start"}, ensure_ascii=False)
            scrub = _ThinkScrubber()
            final_state = None
            err = None
            while True:
                item = q.get(timeout=330)
                if item is _DONE:
                    break
                kind, val = item
                if kind == "delta":
                    txt = scrub.feed(val)
                    if txt:
                        yield "data: %s\n\n" % json.dumps({"type": "delta", "content": txt}, ensure_ascii=False)
                elif kind == "final":
                    final_state = val
                elif kind == "error":
                    err = val
            tail = scrub.flush()
            if tail:
                yield "data: %s\n\n" % json.dumps({"type": "delta", "content": tail}, ensure_ascii=False)
            if err:
                yield "data: %s\n\n" % json.dumps({"type": "error", "error": err}, ensure_ascii=False)
            elif final_state is None:
                yield "data: %s\n\n" % json.dumps({"type": "error", "error": "无最终状态"}, ensure_ascii=False)
            else:
                payload = _finish_payload(final_state, t, uid, history, cfg)
                yield "data: %s\n\n" % json.dumps({"type": "done", "payload": payload}, ensure_ascii=False)
        except Exception as ex:
            yield "data: %s\n\n" % json.dumps({"type": "error", "error": str(ex)[:300]}, ensure_ascii=False)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---- chat UI static mount (2026-09-18) ----
from fastapi.staticfiles import StaticFiles
app.mount("/chat", StaticFiles(directory="/opt/agentstack/chatui", html=True), name="chat")

# ---- chat UI no-cache (2026-09-21 v2.4) ----
# 根治浏览器缓存旧版 index.html 问题（此前改版需手动 Ctrl+F5）
@app.middleware("http")
async def chat_no_cache(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/chat"):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


# ================= v4.1：健康端点（/health/live · /health/ready · /health） =================
# 统一响应结构见 4.1-design 9.1。聚合规则：任一 required 失败 → fail/503；仅 optional 失败 → degraded/200。
# 探活是旁路能力——任何单检查失败只影响 status，不会让 /health 本身 500。
import time as _time

_VERSION = "4.1.0"


def _ch(ok, detail, kind="required", name="", latency_ms=0):
    return {"name": name, "kind": kind, "ok": bool(ok),
            "latency_ms": int(latency_ms), "detail": detail}


def _health_checks():
    """逐项检查，不做网络重试（单次 2s 超时），返回检查明细列表。"""
    out = []

    # 1) 网关：GET {base}/models 且含 agent-main
    t0 = _time.time()
    try:
        import httpx
        base = cfg.require("OPENAI_API_BASE").rstrip("/")
        r = httpx.get(base + "/models", headers={"Authorization": "Bearer %s" % cfg.require("OPENAI_API_KEY")},
                      timeout=2)
        ok = r.status_code == 200 and "agent-main" in r.text
        out.append(_ch(ok, f"HTTP {r.status_code}" + ("" if ok else "（未见 agent-main）"),
                       name="gateway", latency_ms=(_time.time() - t0) * 1000))
    except Exception as e:
        out.append(_ch(False, "网关不可达: %s" % str(e)[:120], name="gateway",
                       latency_ms=(_time.time() - t0) * 1000))

    # 2) Redis：PING
    t0 = _time.time()
    try:
        ok = (bool(_r.ping()))
        out.append(_ch(ok, "PONG" if ok else "PING 返回非真", name="redis",
                       latency_ms=(_time.time() - t0) * 1000))
    except Exception as e:
        out.append(_ch(False, "redis 不可达: %s" % str(e)[:120], name="redis",
                       latency_ms=(_time.time() - t0) * 1000))

    # 3) 沙箱：bridge /docs 200
    t0 = _time.time()
    try:
        import httpx
        sbx = (cfg.get("SANDBOX_URL") or "http://127.0.0.1:8100/run").split(",")[0].strip()
        sbx_base = sbx.split("/run", 1)[0]
        r = httpx.get(sbx_base + "/docs", timeout=2)
        ok = r.status_code == 200
        out.append(_ch(ok, f"/docs {r.status_code}", name="sandbox",
                       latency_ms=(_time.time() - t0) * 1000))
    except Exception as e:
        out.append(_ch(False, "沙箱不可达: %s" % str(e)[:120], name="sandbox",
                       latency_ms=(_time.time() - t0) * 1000))

    # 4) optional：技能库（配置即视为启用，SELECT 1 验证连通）
    dsn = cfg.optional("SKILL_PG_DSN")
    t0 = _time.time()
    if dsn:
        try:
            import psycopg2
            conn = psycopg2.connect(dsn, connect_timeout=2)
            cur = conn.cursor()
            cur.execute("SELECT 1")
            cur.fetchone()
            cur.close()
            conn.close()
            out.append(_ch(True, "SELECT 1 OK", kind="optional", name="skill_pg",
                           latency_ms=(_time.time() - t0) * 1000))
        except Exception as e:
            out.append(_ch(False, "技能库不可达: %s" % str(e)[:120], kind="optional",
                           name="skill_pg", latency_ms=(_time.time() - t0) * 1000))
    else:
        out.append(_ch(False, "SKILL_PG_DSN 未配置，技能检索已禁用", kind="optional",
                       name="skill_pg"))

    # 5) optional：链路追踪（仅配置存在性）
    tracing_ok = bool(cfg.optional("LANGFUSE_PUBLIC_KEY") and cfg.optional("LANGFUSE_HOST"))
    out.append(_ch(tracing_ok,
                   "langfuse 已配置" if tracing_ok else "langfuse 未配置，追踪已禁用",
                   kind="optional", name="tracing"))
    return out


@app.get("/health/live")
def health_live():
    """存活探针：进程能响应即可，不依赖任何外部服务，恒 200。"""
    return {"status": "ok", "component": "orchestrator", "version": _VERSION,
            "checked_at": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime())}


@app.get("/health/ready")
def health_ready():
    checks = _health_checks()
    required_fail = [c for c in checks if c["kind"] == "required" and not c["ok"]]
    if required_fail:
        from fastapi.responses import JSONResponse
        return JSONResponse(
            {"status": "fail", "component": "orchestrator", "version": _VERSION,
             "checked_at": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime()),
             "checks": checks},
            status_code=503)
    return {"status": "ok", "component": "orchestrator", "version": _VERSION,
            "checked_at": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime()),
            "checks": checks}


@app.get("/health")
def health():
    """完整明细，等价 /health/ready 但恒 200（供门户/CLI 聚合读取真实状态）。"""
    checks = _health_checks()
    required_fail = [c for c in checks if c["kind"] == "required" and not c["ok"]]
    status = "fail" if required_fail else (
        "degraded" if any(c["kind"] == "optional" and not c["ok"] for c in checks) else "ok")
    return {"status": status, "component": "orchestrator", "version": _VERSION,
            "checked_at": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime()),
            "checks": checks}
