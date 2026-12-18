#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mock.recorder —— 评测录制器（4.2a / v4.2，收敛哈希来源）

为什么需要它
------------
v3.6 的录制是一次性脚本（从未入库），10-08 录完就丢了：RB-11 / OPS-01 至今
没有 fixture，任何模式都跑不了。本模块把"录制"固化成主干组件：

    真实 LLM ──> [recorder 代理 :9302] ──> LiteLLM(api_base 指向 recorder)
                  │
                  └── 按 task_id/label + turn 落 fixture（request_hash 同源 mock_server）

形态与 mock_server 完全对称：recorder 是"写通道"，mock 是"读通道"，
两者共享同一规范化哈希（json.dumps(messages, ensure_ascii=False, sort_keys=True) → sha256），
录制产物可直接被 mock_server.load_fixtures 消费，不改回放协议（roadmap 4.2 技术要点）。

v4.2：request_hash 收敛到 mock.matching 单一来源（原来 recorder 与
mock_server 各持一份相同实现，易漂移）。

用法
----
    # 1) 起录制代理（上游=真实 LLM 的 OpenAI 端点）
    python3 -m mock.recorder --upstream http://<real-llm>:8000/v1 \
        --port 9302 --label LOOP-rerec --outdir /opt/agentstack/mock/fixtures

    # 2) 网关 api_base 临时指向 http://127.0.0.1:9302/v1，跑目标套件

    # 3) 录完恢复 api_base；产物 rec_<ts>_<label>.jsonl 即回放 fixture
    #    （--sanitize 时同时落 rec_*.sanitize.json 脱敏报告）

SSE：上游流式返回时边转发边重组为完整 OpenAI response（delta 拼接 + tool_calls 合并），
fixture 里存重组结果，meta.stream=true 标记。

fixture_version 2（相对 v1 增量，全部可缺省、向后兼容）：
    meta.model / meta.stream / meta.sanitized / meta.label
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from mock.sanitize import sanitize_obj, sanitize_report, new_mapper
    from mock.matching import request_hash
except ImportError:  # 脚本态直跑
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from mock.sanitize import sanitize_obj, sanitize_report, new_mapper
    from mock.matching import request_hash

AP = argparse.ArgumentParser(description="AgentStackDyno 评测录制器（4.2a）")
AP.add_argument("--upstream", required=True, help="上游 OpenAI 兼容端点，如 http://10.0.0.9:8000/v1")
AP.add_argument("--bind", default="127.0.0.1")
AP.add_argument("--port", type=int, default=9302)
AP.add_argument("--label", default="unlabeled", help="录制会话标签（题号/套件名）")
AP.add_argument("--outdir", default="/opt/agentstack/mock/fixtures")
AP.add_argument("--sanitize", action="store_true", help="对 request/response 内容做脱敏（默认开）")
AP.add_argument("--no-sanitize", dest="sanitize", action="store_false")
AP.set_defaults(sanitize=True)
ARGS = None  # main() 内解析；import 本模块（单测）不触发 argparse

UPSTREAM = FIXDIR = LABEL = OUT_PATH = None
NOW = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
_MAPPER = None


def _init_from_args():
    """main() 调用：解析 CLI 并落模块级配置。"""
    global ARGS, UPSTREAM, FIXDIR, LABEL, OUT_PATH, _MAPPER
    ARGS = AP.parse_args()
    UPSTREAM = ARGS.upstream.rstrip("/")
    FIXDIR = ARGS.outdir.rstrip("/")
    LABEL = ARGS.label
    OUT_PATH = "%s/rec_%s_%s.jsonl" % (FIXDIR, NOW, LABEL)
    _MAPPER = new_mapper() if ARGS.sanitize else None

_LOCK = threading.Lock()
_TURN = {}                # first_user_key -> 已录轮数
_STATS = {"records": 0, "stream": 0, "sanitized": 0}


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def first_user_key(messages):
    """turn 计数键（会话内自洽即可，非匹配键；匹配键见 mock.matching）。"""
    for m in (messages or []):
        if m.get("role") == "user":
            return str(m.get("content", ""))[:200]
    return "_none"


def append_record(rec):
    with _LOCK:
        with open(OUT_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        _STATS["records"] += 1
        if rec.get("meta", {}).get("stream"):
            _STATS["stream"] += 1
        _STATS["sanitized"] += rec.get("meta", {}).get("sanitized", 0)


def reassemble_sse(chunks_text, model_hint=""):
    """SSE data 行重组为完整 OpenAI response（roadmap 4.2 录制器要求）。"""
    content_parts, tool_calls, usage = [], {}, None
    finish_reason, rid, created, model = None, "", 0, model_hint
    for line in chunks_text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            continue
        rid = obj.get("id") or rid
        created = obj.get("created") or created
        model = obj.get("model") or model
        if obj.get("usage"):
            usage = obj["usage"]
        for ch in obj.get("choices") or []:
            delta = ch.get("delta") or {}
            if delta.get("content"):
                content_parts.append(delta["content"])
            for i, tc in enumerate(delta.get("tool_calls") or []):
                slot = tool_calls.setdefault(tc.get("index", i),
                                             {"id": "", "type": "function",
                                              "function": {"name": "", "arguments": ""}})
                slot["id"] = tc.get("id") or slot["id"]
                fn = tc.get("function") or {}
                slot["function"]["name"] += fn.get("name") or ""
                slot["function"]["arguments"] += fn.get("arguments") or ""
            if ch.get("finish_reason"):
                finish_reason = ch["finish_reason"]
    msg = {"role": "assistant",
           "content": "".join(content_parts) if content_parts else None}
    if tool_calls:
        msg["tool_calls"] = [tool_calls[k] for k in sorted(tool_calls)]
    return {"id": rid, "object": "chat.completion", "created": created,
            "model": model,
            "choices": [{"index": 0, "message": msg, "finish_reason": finish_reason}],
            "usage": usage}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/") in ("/health", "/__stats__"):
            self._json(200, {"ok": True, "role": "recorder", "label": LABEL,
                             "out": OUT_PATH, "upstream": UPSTREAM, **_STATS})
        else:
            self._json(404, {"error": "recorder: GET 未支持"})

    def do_POST(self):
        if "/chat/completions" not in self.path:
            self._json(404, {"error": "recorder: 只录 /v1/chat/completions"})
            return
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b"{}"
        try:
            req = json.loads(body.decode("utf-8"))
        except Exception:
            req = {}
        messages = req.get("messages") or []
        stream = bool(req.get("stream"))
        h = request_hash(messages)
        fuk = first_user_key(messages)
        with _LOCK:
            _TURN[fuk] = _TURN.get(fuk, 0) + 1
            turn = _TURN[fuk]
        t0 = time.monotonic()

        upstream_url = UPSTREAM + "/chat/completions"
        up_req = urllib.request.Request(upstream_url, data=body, method="POST")
        up_req.add_header("Content-Type", "application/json")
        auth = self.headers.get("Authorization")
        if auth:
            up_req.add_header("Authorization", auth)

        try:
            up = urllib.request.urlopen(up_req, timeout=300)
        except urllib.error.HTTPError as e:
            err_body = e.read()
            rec = {"fixture_version": 2, "label": LABEL, "turn": turn,
                   "recorded_at": now_iso(), "upstream_path": "/v1/chat/completions",
                   "request": {"model": req.get("model", ""), "messages": messages,
                               "max_tokens": req.get("max_tokens")},
                   "request_hash": h,
                   "response": {"error": err_body.decode("utf-8", "replace")[:500]},
                   "meta": {"status": e.code, "stream": stream, "sanitized": 0,
                            "latency_ms": int((time.monotonic() - t0) * 1000)}}
            append_record(rec)
            self.send_response(e.code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err_body)))
            self.end_headers()
            self.wfile.write(err_body)
            return

        ctype = up.headers.get("Content-Type", "")
        if stream and "text/event-stream" in ctype:
            # SSE：边转发边收集
            self.send_response(up.status)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            buf = []
            try:
                for raw in up:
                    self.wfile.write(raw)
                    self.wfile.flush()
                    buf.append(raw.decode("utf-8", "replace"))
            except Exception:
                pass
            resp = reassemble_sse("".join(buf), req.get("model", ""))
            status = up.status
            up.close()
        else:
            raw = up.read()
            status = up.status
            try:
                resp = json.loads(raw.decode("utf-8"))
            except Exception:
                resp = {"error": raw.decode("utf-8", "replace")[:500]}
            self.send_response(status)
            self.send_header("Content-Type", ctype or "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        sanitized_n = 0
        if ARGS.sanitize:
            req, n1 = sanitize_obj(req, _MAPPER)
            resp, n2 = sanitize_obj(resp, _MAPPER)
            sanitized_n = n1 + n2
        usage = resp.get("usage") or {}
        choices = resp.get("choices") or [{}]
        rec = {"fixture_version": 2, "label": LABEL, "turn": turn,
               "recorded_at": now_iso(), "upstream_path": "/v1/chat/completions",
               "request": {"model": req.get("model", ""), "messages": req.get("messages", messages),
                           "max_tokens": req.get("max_tokens")},
               "request_hash": h, "response": resp,
               "meta": {"status": status, "finish_reason": choices[0].get("finish_reason"),
                        "has_tool_calls": bool(choices[0].get("message", {}).get("tool_calls")),
                        "prompt_tokens": usage.get("prompt_tokens"),
                        "completion_tokens": usage.get("completion_tokens"),
                        "model": resp.get("model") or req.get("model", ""),
                        "stream": stream, "sanitized": sanitized_n,
                        "latency_ms": int((time.monotonic() - t0) * 1000)}}
        append_record(rec)
        if ARGS.sanitize and sanitized_n:
            with _LOCK:  # 脱敏抽检报告随会话更新
                with open(OUT_PATH.rsplit("/", 1)[0] + "/rec_%s_%s.sanitize.json" % (NOW, LABEL),
                          "w", encoding="utf-8") as f:
                    json.dump(sanitize_report(_MAPPER), f, ensure_ascii=False, indent=1)


def main():
    import os
    _init_from_args()
    os.makedirs(FIXDIR, exist_ok=True)
    print("[recorder] %s  upstream=%s  out=%s  label=%s  sanitize=%s"
          % (self_addr(), UPSTREAM, OUT_PATH, LABEL, ARGS.sanitize), flush=True)
    ThreadingHTTPServer((ARGS.bind, ARGS.port), Handler).serve_forever()


def self_addr():
    return "http://%s:%d" % (ARGS.bind, ARGS.port)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("[recorder] 会话结束：%s（%d 条，流式 %d，脱敏命中 %d）"
              % (OUT_PATH, _STATS["records"], _STATS["stream"], _STATS["sanitized"]))
