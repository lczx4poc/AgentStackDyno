#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v4.2 mock 推理服务（剧本回放）—— 纯 stdlib，零外部依赖。

对外提供与真实 LLM 相同的 OpenAI /v1/chat/completions 接口（含流式 SSE），
按录制 fixture 确定性回放。未命中 fixture 的请求返回 404（绝不假答，
让缺口立刻暴露）。独立部署在观测节点（其自身 CPU 不计入被测系统）。

三级匹配（v4.2，见 mock/matching.py 模块说明）：
  exact     request_hash 全等（原行为）
  skeleton  骨架键等价（tool 结果常数化 + 易变值归一）
  deep      轮级模糊（同轨迹 + difflib 相似度门槛），仅 miss 路径触发
/health 的 hits 细分为 exact/skeleton/deep 三档计数，便于观测模糊匹配占比。

速率旋钮（运行时可调，扫档用）：
  rate = 0     -> 非流式整包瞬时返回；流式一次性吐完（TTFT=0，无节奏）
  rate = N>0   -> 推理节奏模拟：总时长 ≈ ttft_ms + completion_tokens/N 秒
  rate = -1    -> ∞ 档：零间隔逐 token 流式（纯流式协议开销上限）
  ttft_ms      -> 首 token 延迟模拟（预填充），默认 0

控制端点:
  GET  /health     -> {"ok":true,"fixtures":N,"exact":..,"skeleton":..,"deep":..,...}
  POST /__rate__   -> {"rate":200,"ttft_ms":100}  运行时调旋钮（rate=-1 表示 ∞）
  GET  /__stats__  -> 命中/未命中计数

用法:
  python3 mock_server.py [--port 9301] [--bind 0.0.0.0]
                         [--fixtures /opt/mock_dev/fixtures] [--logdir /opt/mock_dev/logs]
"""
import argparse
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from mock.matching import (request_hash, skeleton_key, trace,
                               first_user_key, match_request)
except ImportError:  # 脚本态直跑
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from mock.matching import (request_hash, skeleton_key, trace,
                               first_user_key, match_request)

AP = argparse.ArgumentParser(description="v4.2 mock 推理服务")
AP.add_argument("--port", type=int, default=9301)
AP.add_argument("--bind", default="0.0.0.0")
AP.add_argument("--fixtures", default="/opt/mock_dev/fixtures")
AP.add_argument("--logdir", default="/opt/mock_dev/logs")
AP.add_argument("--only-label", default="",
                help="只载入 label 全等的 fixture（v4.2：TB2 每题独立命名空间，可单题回放）")
ARGS = None  # main() 内解析；import 本模块（单测）不触发 argparse

FIXDIR = LOGDIR = LOGFILE = None
RUN_TS = None
CONFLICTS = 0             # request_hash 冲突数（同 hash 不同内容，重录覆盖语义）
FIXTURES = {}             # request_hash -> record（status==200 的行）
SKELETONS = {}            # skeleton_key -> record（同骨架取最新：sorted 载入后写胜）

LOCK = threading.Lock()
STATE = {
    "rate": -1,          # -1 = ∞ 档（默认：回放延迟趋零，再扫档）
    "ttft_ms": 0,
    "hits": 0,
    "miss": 0,
    "reqs": 0,
    "exact": 0,
    "skeleton": 0,
    "deep": 0,
    "per_label": {},     # v4.2: label -> {hits,miss,exact,skeleton,deep}
}


def _init_from_args():
    """main() 调用：解析 CLI 并落模块级配置（import 态不触发）。"""
    global ARGS, FIXDIR, LOGDIR, LOGFILE, RUN_TS
    ARGS = AP.parse_args()
    FIXDIR = ARGS.fixtures
    LOGDIR = ARGS.logdir
    os.makedirs(LOGDIR, exist_ok=True)
    RUN_TS = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    LOGFILE = os.path.join(LOGDIR, "mock_%s.jsonl" % RUN_TS)


_AGENT_TAG_RE = re.compile(r"tb2_agent_([A-Za-z0-9][A-Za-z0-9\-\.]*?)_")


def label_hint(messages):
    """v4.2 标签亲和：从请求 messages 抽容器名 -> label（tb2-<task>）。
    并发回放防跨题 skeleton 污染；非 TB2 流量返回 None（全局池）。"""
    try:
        m = _AGENT_TAG_RE.search(json.dumps(messages, ensure_ascii=False))
        return ("tb2-" + m.group(1)) if m else None
    except Exception:
        return None


def rewrite_container(resp, messages):
    """v4.2：把响应中的本任务容器名重写为当前 trial 容器名。
    录制响应的 tool_calls 内嵌录制时容器名（tb2_agent_<task>_<record_tag>）；
    并发回放每 trial 独立 tag，名字必然漂移。请求 messages 里必有当前容器名
    （agent query 生成），取同任务名替换。仅改本任务名，不动其他内容。"""
    try:
        hint = label_hint(messages)
        if not hint:
            return resp
        task = hint[len("tb2-"):]
        pat = re.compile(r"tb2_agent_%s_[A-Za-z0-9_\-]+" % re.escape(task))
        cur = pat.findall(json.dumps(messages, ensure_ascii=False))
        if not cur:
            return resp
        cur = cur[-1]
        s = json.dumps(resp, ensure_ascii=False)
        s2 = pat.sub(cur, s)
        # v4.2 跨节点：响应内嵌录制宿主 IP（控制节点）→ 当前节点 IP
        # （请求提示词必含 "docker 宿主机 <ip>"；控制节点本地回放时 no-op 幂等）
        m = re.search(r"docker 宿主机 (\d{1,3}(?:\.\d{1,3}){3})",
                      json.dumps(messages, ensure_ascii=False))
        if m and m.group(1) != "192.0.2.10":
            s2 = s2.replace("192.0.2.10", m.group(1))
        if s2 != s:
            return json.loads(s2)
        return resp
    except Exception:
        return resp


def load_fixtures():
    """载入全部 .jsonl fixture：exact 键 + skeleton 键（同键后写胜=最新录制）。"""
    global CONFLICTS
    n = 0
    for fn in sorted(os.listdir(FIXDIR)):
        if not fn.endswith(".jsonl"):
            continue
        for line in open(os.path.join(FIXDIR, fn), encoding="utf-8"):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if rec.get("meta", {}).get("status") != 200:
                continue  # 401/5xx 等错误行不作为回放素材
            if ARGS and ARGS.only_label and rec.get("label") != ARGS.only_label:
                continue  # v4.2：label 命名空间过滤（import 态 ARGS=None 时不过滤）
            h = rec.get("request_hash") or request_hash(rec.get("request", {}).get("messages", []))
            with LOCK:
                if h in FIXTURES:
                    CONFLICTS += 1
                FIXTURES[h] = rec
                SKELETONS[skeleton_key(rec["request"].get("messages", []))] = rec
            n += 1
    return n


def log_line(obj):
    with LOCK:
        with open(LOGFILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def split_tokens(text, n_tokens):
    """把 content 切成 n_tokens 块（mock 语义下 token 只需自洽）"""
    if n_tokens <= 0 or not text:
        return [text] if text else []
    n = min(n_tokens, max(1, len(text)))
    per = max(1, len(text) // n)
    chunks, i = [], 0
    while i < len(text) and len(chunks) < n - 1:
        chunks.append(text[i:i + per])
        i += per
    if i < len(text):
        chunks.append(text[i:])
    return chunks


def sse_line(chunk_obj):
    return "data: %s\n\n" % json.dumps(chunk_obj, ensure_ascii=False)


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            with LOCK:
                self._json(200, {"ok": True, "fixtures": len(FIXTURES),
                                 "conflicts": CONFLICTS,
                                 "reqs": STATE["reqs"], "hits": STATE["hits"],
                                 "miss": STATE["miss"],
                                 "exact": STATE["exact"],
                                 "skeleton": STATE["skeleton"],
                                 "deep": STATE["deep"],
                                 "rate": STATE["rate"], "ttft_ms": STATE["ttft_ms"],
                                 "per_label": STATE["per_label"],
                                 "logfile": LOGFILE})
        elif self.path == "/__stats__":
            with LOCK:
                self._json(200, {"rate": STATE["rate"], "hits": STATE["hits"],
                                 "miss": STATE["miss"], "exact": STATE["exact"],
                                 "skeleton": STATE["skeleton"], "deep": STATE["deep"]})
        else:
            self._json(404, {"error": "not found", "path": self.path})

    def do_POST(self):
        if self.path == "/__rate__":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                obj = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                obj = {}
            with LOCK:
                if "rate" in obj:
                    STATE["rate"] = int(obj["rate"])
                if "ttft_ms" in obj:
                    STATE["ttft_ms"] = int(obj["ttft_ms"])
                cur = (STATE["rate"], STATE["ttft_ms"])
            self._json(200, {"ok": True, "rate": cur[0], "ttft_ms": cur[1]})
            return

        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        try:
            req = json.loads(body.decode("utf-8")) if body else {}
        except Exception:
            req = {}
        if not isinstance(req, dict) or "messages" not in req:
            self._json(400, {"error": "invalid request: messages required"})
            return

        messages = req.get("messages", [])
        h = request_hash(messages)
        t0 = time.time()
        with LOCK:
            STATE["reqs"] += 1
            # 三级匹配（exact/skeleton 为 O(1)；deep 仅 miss 路径 O(N) 扫描）
            rec, mode = match_request(messages, FIXTURES, SKELETONS)

        if rec is None:
            with LOCK:
                STATE["miss"] += 1
                _hint = label_hint(messages)
                if _hint:
                    _pl = STATE["per_label"].setdefault(_hint, {})
                    _pl["miss"] = _pl.get("miss", 0) + 1
            log_line({"ts": now_iso(), "hash": h, "mode": "miss",
                      "first_user": first_user_key(messages)[:100],
                      "trace": list(trace(messages)),
                      "n_msgs": len(messages),
                      "client": self.client_address[0],
                      "elapsed_ms": round((time.time() - t0) * 1000)})
            self._json(404, {"error": {"message": "fixture_not_found: no recorded script for this request",
                                       "type": "mock_miss", "request_hash": h}})
            return

        with LOCK:
            STATE["hits"] += 1
            STATE[mode] = STATE.get(mode, 0) + 1
            _pl = STATE["per_label"].setdefault(rec.get("label") or "unknown", {})
            _pl["hits"] = _pl.get("hits", 0) + 1
            _pl[mode] = _pl.get(mode, 0) + 1
            rate = STATE["rate"]
            ttft_ms = STATE["ttft_ms"]

        meta = rec.get("meta", {})
        c_tokens = meta.get("completion_tokens") or 0
        stream = bool(req.get("stream"))
        resp = rec.get("response", {})
        label = rec.get("label")
        turn = rec.get("turn")

        # v4.2：TB2 并发回放的容器名改写（响应内嵌录制时容器名 → 当前名）
        if stream and label and label.startswith("tb2-"):
            log_line({"ts": now_iso(), "label": label, "note":
                      "stream+tb2: container rewrite skipped"})
        elif label and label.startswith("tb2-"):
            resp = rewrite_container(resp, messages)

        try:
            if stream:
                self._stream_response(req, resp, rate, ttft_ms, c_tokens)
            else:
                self._full_response(resp, rate, ttft_ms, c_tokens)
        except (BrokenPipeError, ConnectionResetError):
            return

        elapsed_ms = round((time.time() - t0) * 1000)
        log_line({"ts": now_iso(), "hash": h[:16], "label": label, "turn": turn,
                  "mode": mode, "stream": stream, "rate": rate, "ttft_ms": ttft_ms,
                  "completion_tokens": c_tokens, "elapsed_ms": elapsed_ms,
                  "client": self.client_address[0]})

    # ---------- 非流式：睡满模拟时长后整包返回 fixture 原样响应 ----------
    def _full_response(self, resp, rate, ttft_ms, c_tokens):
        if rate and rate > 0:
            time.sleep(ttft_ms / 1000.0 + c_tokens / float(rate))
        elif rate == 0:
            time.sleep(ttft_ms / 1000.0)
        # rate=-1（∞ 档）：零延迟
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        payload = json.dumps(resp, ensure_ascii=False).encode("utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    # ---------- 流式：OpenAI chunk 协议合成，按 token 匀速吐出 ----------
    def _stream_response(self, req, resp, rate, ttft_ms, c_tokens):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        model = req.get("model", "mock")
        cid = "chatcmpl-mock-%d" % int(time.time() * 1000)
        created = int(time.time())
        base = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model}
        ch0 = (resp.get("choices") or [{}])[0]
        msg = ch0.get("message") or {}
        finish = ch0.get("finish_reason") or "stop"
        tcs = msg.get("tool_calls")

        def send(text):
            data = text.encode("utf-8")
            self.wfile.write(("%x\r\n" % len(data)).encode() + data + b"\r\n")
            self.wfile.flush()

        if ttft_ms > 0:
            time.sleep(ttft_ms / 1000.0)

        # 首 chunk：role
        send(sse_line({**base, "choices": [{"index": 0, "delta": {"role": "assistant"},
                                            "finish_reason": None}]}))

        interval = 0.0 if rate in (0, -1) else 1.0 / rate

        if tcs:
            # tool_calls 流式合成：id/name 先行，arguments 分块增量
            for ti, tc in enumerate(tcs):
                fn = tc.get("function", {})
                send(sse_line({**base, "choices": [{"index": 0, "delta": {"tool_calls": [{
                    "index": ti, "id": tc.get("id") or ("call_%d" % ti), "type": "function",
                    "function": {"name": fn.get("name"), "arguments": ""}}]},
                    "finish_reason": None}]}))
                args = fn.get("arguments") or ""
                n_arg = max(1, c_tokens // max(1, len(tcs)))
                for piece in split_tokens(args, n_arg):
                    send(sse_line({**base, "choices": [{"index": 0, "delta": {"tool_calls": [{
                        "index": ti, "function": {"arguments": piece}}]},
                        "finish_reason": None}]}))
                    if interval > 0:
                        time.sleep(interval)
        else:
            content = msg.get("content") or ""
            for piece in split_tokens(content, c_tokens):
                send(sse_line({**base, "choices": [{"index": 0, "delta": {"content": piece},
                                                    "finish_reason": None}]}))
                if interval > 0:
                    time.sleep(interval)

        # 收尾 chunk：finish_reason + [DONE]
        send(sse_line({**base, "choices": [{"index": 0, "delta": {},
                                            "finish_reason": finish}]}))
        send("data: [DONE]\n\n")
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


def main():
    _init_from_args()
    n = load_fixtures()
    srv = ThreadingHTTPServer((ARGS.bind, ARGS.port), Handler)
    sys.stderr.write("[mock] listening %s:%d, fixtures=%d (conflicts=%d), log=%s\n"
                     % (ARGS.bind, ARGS.port, n, CONFLICTS, LOGFILE))
    sys.stderr.flush()
    srv.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
