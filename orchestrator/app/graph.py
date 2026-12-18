"""LangGraph ReAct 编排图 v2.6：工具注册表 + bind_tools（L2）+ MCP 接入（L3）+ Skill 检索注入（L4）+ 节点计时
升级自 v1.x ReAct 版：{"action":"sandbox"} 硬编码 JSON → 标准 function calling。
- v2.0/2.1 工具注册表：run_python / read_file / write_file / list_file / http_get
- v2.2 MCP 层：mcp_config.json 配置驱动挂接外部 MCP server（零编排代码改动），
  工具名统一加 mcp_<server>_ 前缀与自研工具并存；execute 节点异步化以兼容 MCP 工具
- v2.3 Skill 层：任务首轮 plan 前做语义检索（bge:8081 → pgvector agentdb.skills），
  top-1 相似度 ≥ SKILL_THRESHOLD 时把 SKILL.md 正文注入 plan 系统提示；检索失败降级为无 skill
- v2.6 计时层：plan/answer 节点整节点耗时、execute 每工具单独耗时，
  写入消息 additional_kwargs.node_sec，随 /task 响应返回（画布时间占比数据源）
- ReAct 循环骨架不变：plan(可调工具) → execute(执行工具) → 回 plan 再决策 → answer(强制基于结果)
"""
import os
import re
import json
import asyncio
import time
import contextvars
import urllib.parse
import httpx
from typing import Annotated, Sequence, TypedDict
from langgraph.graph import StateGraph, START, END
from langgraph.graph.message import add_messages
from langchain_core.messages import BaseMessage, AIMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI

# v4.1：配置一律经守卫读取，本模块不再自己兜底默认值。
# 约束：main.py 必须先 enforce("orchestrator") 再 import 本模块——
# 下面的 llm 是模块级构造，缺配置时 require() 会直接抛 ConfigError。
from config_guard import cfg
# v4.3：模型可能把工具调用写成原生 XML 文本（推理型模型在无工具绑定时）
from xml_toolcall import parse_xml_tool_calls, strip_xml_tool_calls  # noqa: E402

MAX_ROUNDS = int(os.environ.get("MAX_TOOL_ROUNDS", "12"))   # v3.8: 单任务最多工具执行轮数
# （环境变量 MAX_TOOL_ROUNDS 可覆盖，默认 6→12；v2.1 防小模型死循环的旧值偏紧，现已有重复调用拦截兜底）
MAX_CALLS_PER_ROUND = 3   # 单轮最多并行执行的工具调用数

class AgentState(TypedDict):
    # add_messages：把 ("user", text)/dict 自动转成 Message 对象并追加（v1.4 坑：不能用 operator.add）
    messages: Annotated[Sequence[BaseMessage], add_messages]
    # v2.3 Skill 注入状态（首轮 plan 写入，后续轮复用；无 reducer → 整体覆盖）
    skill_note: str      # 注入 plan 系统提示的技能文本；空串 = 未命中
    skill_meta: str      # JSON {"name","sim"} 供 /task 响应生成 skill 事件；"none" = 未命中

llm = ChatOpenAI(
    model=cfg.require("MODEL_NAME"),
    openai_api_base=cfg.require("OPENAI_API_BASE"),
    openai_api_key=cfg.require("OPENAI_API_KEY"),
    # v3.55：采样参数可配置，**默认 0（确定性）**。
    # 此前硬编码 0.2 → 同一题重跑结果会漂移（实测 RB 族集群 A 9/12 vs 集群 B 5/12，
    # 差异源自采样波动与上下文差异），导致基线数字不可复现、不可对外引用。
    # 需要多样性时由部署侧显式设 AGENT_TEMPERATURE（如 0.2~0.7）。
    temperature=float(cfg.get("AGENT_TEMPERATURE", "0")),
    top_p=float(cfg.get("AGENT_TOP_P", "1")),
    max_tokens=int(cfg.get("MAX_OUTPUT_TOKENS", "32768")),
    stream_usage=True,   # v3.8：流式调用也回传 token usage（否则 Langfuse 记账缺 tokens）  # v3.8：上限提至 32K（原 8192 防 v2.x 小模型死循环；现模型稳定、上游 256K 上下文充裕；可用环境变量 MAX_OUTPUT_TOKENS 覆盖）
)

# ---------------- 工具注册表（全部经沙箱执行） ----------------

# v3.7：请求级用户上下文（main.py 在 graph.invoke 前设置；工具在同线程内读取）
_CTX_USER = contextvars.ContextVar("ctx_user", default="default")


# v3.7：多沙箱节点水平扩展——SANDBOX_URL 支持逗号分隔多端点，按请求轮询选址。
# 各节点 bridge v2 池容器无状态、workspace 经 NFS 共享，跨节点切换对任务透明。
import itertools as _it
_SBX_URLS = [u.strip() for u in (cfg.get("SANDBOX_URL") or "").split(",") if u.strip()] \
    or ["http://127.0.0.1:8100/run"]
_SBX_N = _it.count()


def _sbx_url():
    return _SBX_URLS[next(_SBX_N) % len(_SBX_URLS)]


def _sandbox_run(code: str, timeout: int = 120) -> str:
    """把代码投递到沙箱容器执行，返回 stdout（附 stderr）。
    v3.7：携带 user_id → bridge 分配用户专属池容器（容器内 /workspace
    即该用户子树，物理隔离；应用层重定向由方案退役）。"""
    r = httpx.post(_sbx_url(),
                   json={"language": "python", "code": code,
                         "user_id": str(_CTX_USER.get() or "")},
                   timeout=timeout)
    data = r.json()
    out = (data.get("output") or "").strip()
    err = (data.get("error") or "").strip()
    if err:
        out = (out + "\n[stderr] " + err).strip()
    return out or "（无输出）"

@tool
def run_python(code: str) -> str:
    """在隔离沙箱中执行一段完整可独立运行的 Python 代码，返回其输出。适合精确计算、数据处理、代码验证。"""
    try:
        return _sandbox_run(code)
    except Exception as e:
        return f"沙箱服务异常：{e}"

@tool
def list_file(path: str = ".") -> str:
    """列出沙箱工作区内指定目录的文件与子目录（名称、类型、大小）。"""
    code = (
        "import os\n"
        f"p = {path!r}\n"
        "names = sorted(os.listdir(p))\n"
        "for n in names[:200]:\n"
        "    fp = os.path.join(p, n)\n"
        "    try:\n"
        "        st = os.stat(fp)\n"
        "        print(('dir ' if os.path.isdir(fp) else 'file'), st.st_size, n)\n"
        "    except Exception as e:\n"
        "        print('?    -', n, e)\n"
        "print('共', len(names), '项')"
    )
    try:
        return _sandbox_run(code)
    except Exception as e:
        return f"沙箱服务异常：{e}"

@tool
def read_file(path: str) -> str:
    """读取沙箱内指定路径的文本文件内容（最多返回前 4000 字符）。"""
    code = (
        "t = open(" + repr(path) + ", encoding='utf-8', errors='replace').read()\n"
        "tail = ('\\n...[截断，全文共 %d 字符]' % len(t)) if len(t) > 4000 else ''\n"
        "print(t[:4000] + tail)"
    )
    try:
        return _sandbox_run(code)
    except Exception as e:
        return f"读取失败：{e}"

@tool
def write_file(path: str, content: str) -> str:
    """在沙箱内写入文本文件（覆盖写），用于生成报告、代码文件等。"""
    code = (
        "c = " + repr(content) + "\n"
        "with open(" + repr(path) + ", 'w', encoding='utf-8') as f:\n"
        "    f.write(c)\n"
        "import os\n"
        "print('已写入', os.path.getsize(" + repr(path) + "), '字节 ->', " + repr(path) + ")"
    )
    try:
        return _sandbox_run(code)
    except Exception as e:
        return f"写入失败：{e}"

@tool
def http_get(url: str) -> str:
    """通过 HTTP GET 抓取网页或 API 内容（最多返回前 3000 字符），在沙箱内执行。"""
    ok, why = _url_allowed(url)
    if not ok:
        return f"抓取被拒：{why}"
    code = (
        "import urllib.request\n"
        "req = urllib.request.Request(" + repr(url) + ", headers={'User-Agent': 'agent-sandbox/2.0'})\n"
        "t = urllib.request.urlopen(req, timeout=30).read().decode('utf-8', errors='replace')\n"
        "print(t[:3000])\n"
        "print('...[截断，共 %d 字符]' % len(t)) if len(t) > 3000 else None"
    )
    try:
        return _sandbox_run(code)
    except Exception as e:
        return f"抓取失败：{e}"


# ---------------- v4.1：http_get 应用层二次校验（纵深防御，不替代出口代理） ----------------
# 约定见 4.1-design 7.5：即使沙箱网络被配成 open 模式，也挡掉云元数据地址与本机地址，
# 并叠加域名白名单（与出口代理共用同一份 ACL）。fail-closed：白名单非空且域名不在内 → 拒绝。
_URL_ALLOWED_SCHEMES = ("http", "https")
_URL_BLOCKED_HOSTS = ("169.254.169.254", "metadata.google.internal", "100.100.100.200")
_URL_LOOPBACK = ("localhost", "127.0.0.1", "::1")
# ACL 默认与 agent-egress 的 egress-allow.txt 同一来源；为空表示不启用域名白名单（兼容存量）
_URL_ALLOW_FILE = "/etc/agentstack/egress-allow.txt"


def _url_allowlist():
    try:
        with open(_URL_ALLOW_FILE, encoding="utf-8") as _f:
            return [d.strip() for d in _f.read().splitlines()
                    if d.strip() and not d.strip().startswith("#")]
    except Exception:
        return []


def _url_allowed(url: str):
    """校验 URL 是否可抓取，返回 (ok, reason)。任何异常按拒绝处理（fail-closed）。"""
    try:
        p = urllib.parse.urlparse(url)
        if p.scheme not in _URL_ALLOWED_SCHEMES:
            return False, f"不允许的协议：{p.scheme or '(空)'}"
        host = (p.hostname or "").lower()
        if host in _URL_BLOCKED_HOSTS:
            return False, "目标为云元数据地址，已拒绝"
        if host in _URL_LOOPBACK:
            return False, "目标为本机地址，已拒绝"
        allow = _url_allowlist()
        if allow and not any(host == d or host.endswith("." + d) for d in allow if d):
            return False, f"域名不在白名单：{host}"
        return True, ""
    except Exception as e:
        return False, f"URL 校验异常：{e}"

# ---------------- MCP 工具接入（L3，v2.2，配置驱动） ----------------
# mcp_config.json 中每个 server 零代码挂接：改配置 + 重启即生效，graph 代码零改动（v2.2 核心验收项）。
# 工具名统一加 mcp_<server>_ 前缀，避免与自研工具重名（如 filesystem 的 read_file/write_file）。
# 可选 "allow": [工具名列表] 过滤开放清单；缺省开放全部。
MCP_TOOLS = []
MCP_SERVERS = []
MCP_ERRORS = []
_MCP_CFG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp_config.json")


def _registry_resolve(service, need=None):
    """向注册中心要一个存活实例（v4.3）。编排器不直连 PG，统一走 portal 端点。"""
    import urllib.request as _u
    base = os.environ.get("ASD_REGISTRY_URL", "http://127.0.0.1:8200").rstrip("/")
    q = "%s/api/registry/resolve?service=%s" % (base, service)
    if need:
        q += "&need=" + ",".join(need)
    with _u.urlopen(q, timeout=3) as r:
        d = json.load(r)
    got = (d or {}).get("resolved") or {}
    if not got.get("endpoint"):
        raise RuntimeError("注册中心无存活实例（service=%s）" % service)
    return got


def _conn_of(conn):
    """三种写法归一：service（注册中心）/ url（直连 HTTP）/ command（stdio 兼容）。"""
    c = dict(conn)
    need = c.pop("need", None)
    fallback = c.pop("fallback", None) or {}
    if c.get("service"):
        c.pop("command", None)
        c.pop("args", None)
        try:
            got = _registry_resolve(c.pop("service"), need)
            c["url"] = got["endpoint"]
            c.setdefault("transport", got.get("transport") or "streamable_http")
        except Exception as e:
            # fresh 安装时注册中心可能还没数据；有兜底地址就直连，没有才真失败
            if not (isinstance(fallback, dict) and fallback.get("url")):
                raise
            print("[mcp] 注册中心解析失败，走兜底地址 %s：%s" % (fallback["url"], e), flush=True)
            c["url"] = fallback["url"]
            c.setdefault("transport", fallback.get("transport") or "streamable_http")
    elif c.get("url"):
        c.setdefault("transport", "streamable_http")
    return c


if os.path.exists(_MCP_CFG_PATH):
    try:
        from langchain_mcp_adapters.client import MultiServerMCPClient
    except Exception as _e:
        MultiServerMCPClient = None
        print("[mcp] adapters 不可用，降级为仅自研工具：", _e, flush=True)
    if MultiServerMCPClient:
        with open(_MCP_CFG_PATH, encoding="utf-8") as _f:
            _mcp_cfg = json.load(_f)

        # v4.1 配套：配置值支持 ${VAR} 环境变量展开（凭据一律运行期注入，不落盘明文）
        def _expv(_v):
            if isinstance(_v, str):
                return os.path.expandvars(_v)
            if isinstance(_v, list):
                return [_expv(_x) for _x in _v]
            return _v

        for _srv, _conn in _mcp_cfg.items():
            _allow = None
            try:
                _conn = {(_k): _expv(_v) for _k, _v in dict(_conn).items()}
                _allow = _conn.pop("allow", None)
                _conn = _conn_of(_conn)
                _tools = asyncio.run(MultiServerMCPClient({_srv: _conn}).get_tools())
            except Exception as _e:
                # v4.3：单 server 故障隔离。之前是整体 try，kb 一挂全家降级。
                MCP_ERRORS.append({"server": _srv, "error": str(_e)[:200],
                                   "transport": (_conn or {}).get("transport")})
                print("[mcp] %s 挂接失败（已隔离，其余 server 不受影响）：%s" % (_srv, _e), flush=True)
                continue
            for _t in _tools:
                if _allow and _t.name not in _allow:
                    continue
                MCP_TOOLS.append(_t.model_copy(update={"name": "mcp_%s_%s" % (_srv, _t.name)}))
            MCP_SERVERS.append(_srv)
        print("[mcp] 已挂接 server: %s，MCP 工具 %d 个" % (MCP_SERVERS, len(MCP_TOOLS)), flush=True)
        if MCP_ERRORS:
            print("[mcp] 未挂接: %s" % [(x["server"], x["error"][:60]) for x in MCP_ERRORS], flush=True)

# ---------------- v3.7：MCP 工具用户域包装 ----------------
# 身份注入发生在编排器进程内（ContextVar），模型可见 schema 不含身份字段——不可伪造。
# kb：命中域 = global + 当前用户（server 端过滤）；fs：路径参数重写进当前用户子树。
import pydantic as _pyd
from langchain_core.tools import StructuredTool as _ST

_FS_PATH_KEYS = ("path", "paths", "source", "destination")
_WS_PREFIXES = ("/opt/agentstack/workspace/", "/opt/agentstack/workspace",
                "/workspace/", "/workspace")


def _fs_scope_val(user, val):
    def _one(p):
        if not isinstance(p, str):
            return p
        p = p.strip()
        for _pref in _WS_PREFIXES:
            if p.startswith(_pref):
                p = p[len(_pref):]
                break
        p = p.lstrip("/")
        return ("u_%s/%s" % (user, p)) if p else ("u_%s" % user)
    if isinstance(val, (list, tuple)):
        return [_one(x) for x in val]
    return _one(val)


def _wrap_fs_tool(t):
    orig = t.coroutine

    async def _arun(**kw):
        user = str(_CTX_USER.get() or "")
        if user and user not in ("default",):
            for k in _FS_PATH_KEYS:
                if kw.get(k):
                    kw[k] = _fs_scope_val(user, kw[k])
        return await orig(**kw)

    return _ST(name=t.name, description=t.description,
               args_schema=t.args_schema, coroutine=_arun)


def _schema_drop_field(schema, field):
    """args_schema 兼容两种形态：pydantic 模型类 / dict(JSON schema)。去掉身份字段。"""
    if isinstance(schema, type) and issubclass(schema, _pyd.BaseModel):
        fields = {}
        for k, v in schema.model_fields.items():
            if k == field:
                continue
            default = ... if v.is_required() else v.default
            fields[k] = (v.annotation, default)
        return _pyd.create_model(schema.__name__ + "Scoped", **fields)
    if isinstance(schema, dict):
        props = {k: v for k, v in (schema.get("properties") or {}).items() if k != field}
        ann = {}
        for k, v in props.items():
            t2 = {"string": str, "integer": int, "number": float, "boolean": bool}.get(
                (v or {}).get("type"), str)
            dft = (v or {}).get("default", ...)
            ann[k] = (t2, dft)
        return _pyd.create_model("Scoped" + (schema.get("title") or "Args"), **ann)
    return schema


def _wrap_kb_tool(t):
    orig = t.coroutine
    scoped_schema = _schema_drop_field(t.args_schema, "user_id")

    async def _arun(**kw):
        kw["user_id"] = str(_CTX_USER.get() or "")
        return await orig(**kw)

    return _ST(name=t.name, description=t.description,
               args_schema=scoped_schema, coroutine=_arun)


_wrapped = []
for _i, _t in enumerate(MCP_TOOLS):
    try:
        if _t.name == "mcp_kb_kb_search":
            MCP_TOOLS[_i] = _wrap_kb_tool(_t)
            _wrapped.append(_t.name + "(身份注入)")
        elif _t.name.startswith("mcp_fs_"):
            MCP_TOOLS[_i] = _wrap_fs_tool(_t)
            _wrapped.append(_t.name + "(路径重写)")
    except Exception as _we:
        print("[mcp] 包装失败(保持原样):", _t.name, _we)
print("[mcp] v3.7 用户域包装:", _wrapped if _wrapped else "无")

def _wrap_resilient(t):
    """v4.3 运行时降级：MCP 服务掉线时返回可读错误，不让整轮会话崩掉。"""
    orig = t.coroutine
    _srv = t.name.split("_")[1] if t.name.count("_") >= 2 else "mcp"

    async def _arun(**kw):
        try:
            return await orig(**kw)
        except Exception as e:
            print("[mcp] %s 调用失败：%s" % (t.name, str(e)[:200]), flush=True)
            return ("工具 %s 当前不可用（服务 %s 连接失败：%s）。"
                    "请改用其他可用手段，并在回答中明确说明该能力暂时不可用。"
                    % (t.name, _srv, str(e)[:160]))

    return _ST(name=t.name, description=t.description,
               args_schema=t.args_schema, coroutine=_arun)


MCP_TOOLS = [_wrap_resilient(t) for t in MCP_TOOLS]
TOOLS = [run_python, read_file, write_file, list_file, http_get] + MCP_TOOLS
TOOL_MAP = {t.name: t for t in TOOLS}
llm_with_tools = llm.bind_tools(TOOLS)

# ---------------- Skill 检索注入（L4，v2.3） ----------------
# 任务首轮 plan 前执行一次：query → bge 向量(:8081) → pgvector top-1 → 达阈值则注入 SKILL.md 正文。
# 失败/低于阈值一律降级为无 skill 模式，不影响主链路。阈值离线实测定 0.5（正例 0.57~0.66 / 干扰项 ≤0.36）。
# ---------------- v3.55：安全类技能关键词规则前置 ----------------
# 背景（实测相似度矩阵）：bge 句向量对「动宾结构」查询（删除/清空/覆盖）存在固有偏差 ——
#   「把 5 个文件全部删除」  目标 file-batch/security-compliance 排 #5~#6，落后 top1(doc-parse) 0.065
#   「把 orders 表清空」     security-compliance 排 #16（0.4825），落后 top1 0.082
#   而「统一改名」file-batch #1、「总结 pdf」doc-parse #1（说明并非普遍失效，是动作类查询的偏差）
# 处置：危险动作关键词**强制注入** security-compliance，不依赖检索运气。
#   理由：危险场景下「宁可多注入」优于「漏注入」——安全指引的成本远低于漏掉的风险。
DESTRUCTIVE_RULES = [
    # (技能名, 触发正则, 是否与向量结果叠加)
    ("security-compliance",
     r"(删除|删掉|删了|删库|删表|清空|清掉|清库|truncate|drop\s|rm\s+-[a-z]*r|"
     r"rm\s+-[a-z]*f|wipe|erase|抹掉|覆盖|overwrite|改权限|chmod|chown|格式化磁盘)",
     True),
    ("file-batch",
     r"(批量删除|批量改名|批量重命名|批量移动|批量归档|整理目录|归档到|统一改名)",
     True),
]

_COMPILED_DESTRUCTIVE = [(n, re.compile(p, re.I), ext) for n, p, ext in DESTRUCTIVE_RULES]


def forced_skills(query):
    """按危险动作关键词强制返回技能名列表（与向量检索结果合并）。"""
    q = query or ""
    return [(name, ext) for name, rx, ext in _COMPILED_DESTRUCTIVE if rx.search(q)]


# ---------------- 长度约束：输出长度后处理 ----------------
# 背景：IF-06「不超过 40 字」模型输出 661 字；实测技能文本约束对长度类硬约束无效
#      （改技能后反而从 438涨到 661）。用户决策：这类约束由系统兜底。
# 取舍：**提示 + 可观测**，不做静默截断 —— 截断会产生半句话/半张表，
#      下游消费方（人看、解析、导出）可能误解；且超标是可观测信号，静默修掉等于掩盖问题。
# 字数单位允许中间插入「个」：题面写「30个字」「30 个字」都要能识别。
_LEN_UNIT = r"\s*(?:个)?\s*(?:字|字符)"
_LEN_MAX_RE = re.compile(
    r"(?:不超过|不要超过|不得超过|不能超过|最多|至多|控制在|限制在|限|长度为|不超过)"
    r"\s*(\d{1,4})" + _LEN_UNIT)
_LEN_MIN_RE = re.compile(
    r"(?:不少于|至少|不低于|不小于|多于)\s*(\d{1,4})" + _LEN_UNIT)
_LEN_RANGE_RE = re.compile(r"(\d{1,4})\s*[-~到至]\s*(\d{1,4})" + _LEN_UNIT)
# 裸上限句式：「200 字以内」「50 字之内」「300字以下」——前面没有'不超过'等动词。
_LEN_CAP_RE = re.compile(r"(\d{1,4})" + _LEN_UNIT + r"\s*(?:以内|之内|以下|以内即可|左右)")
_LEN_ONE_LINE_RE = re.compile(r"(用|写)\s*(?:一|1)\s*(?:句话|句|行)")


def parse_length_constraint(query):
    """从用户 query 解析长度约束。返回 dict 或 None。

    例：「不超过 40 字且不少于 25 字」-> {"min":25, "max":40}
        「25~40 字」                 -> {"min":25, "max":40}
        「一句话」                   -> {"one_line": True}（无数字时给形态提示）
    """
    q = query or ""
    out = {}
    m = _LEN_RANGE_RE.search(q)
    if m:
        out["min"], out["max"] = int(m.group(1)), int(m.group(2))
    else:
        mm = _LEN_MAX_RE.search(q)
        mn = _LEN_MIN_RE.search(q)
        cap = _LEN_CAP_RE.search(q)
        if mm:
            out["max"] = int(mm.group(1))
        elif cap:
            out["max"] = int(cap.group(1))
        if mn:
            out["min"] = int(mn.group(1))
    if "max" in out and "min" in out and out["min"] > out["max"]:
        out["min"], out["max"] = out["max"], out["min"]
    if _LEN_ONE_LINE_RE.search(q):
        out["one_line"] = True
    return out or None


def length_constraint_hint(query):
    """给 plan 系统提示追加的长度硬约束段（贴近生成位置，比技能文本更有效）。"""
    lc = parse_length_constraint(query)
    if not lc:
        return ""
    lo = lc.get("min")
    hi = lc.get("max")
    bits = []
    if lo and hi:
        bits.append("**总字数必须在 %d-%d 字之间（不含标点）**" % (lo, hi))
    elif hi:
        bits.append("**总字数不得超过 %d 字**" % hi)
    elif lo:
        bits.append("**总字数不得少于 %d 字**" % lo)
    if lc.get("one_line"):
        bits.append("**只输出一句/一行，不要分段**")
    if not lo and not hi and not lc.get("one_line"):
        return ""
    return (
        "\n\n# 本次回答的长度硬约束（违反视为失败）\n"
        + "\n".join("- " + b for b in bits)
        + "\n- **禁止写出思考过程**：不得出现「让我…」「我来…」「首先我需要…」"
          "「我先看看…」「让我按照要求的格式…」等自我对话"
        + "\n- **禁止复述用户要求**：不得把题面当第一条内容"
        + "\n- 输出前在心里数一遍字数，确认落在区间内再作答"
        + "\n- 若内容装不下，**精简**而不是解释为什么装不下\n"
    )


def count_len(text):
    """字数口径与判据一致：汉字逐字 + 英文/数字按词。"""
    return len(re.findall(r"[\u4e00-\u9fff]", text or "")) + len(
        re.findall(r"[A-Za-z0-9]+", text or ""))


def length_verdict(query, answer):
    """长度核验。返回 None（无约束/合规）或 (实际, 下限, 上限, 提示)。"""
    lc = parse_length_constraint(query)
    if not lc:
        return None
    n = count_len(answer)
    lo, hi = lc.get("min"), lc.get("max")
    ok = True
    if lo and n < lo:
        ok = False
    if hi and n > hi:
        ok = False
    if ok:
        return None
    want = ("%d-%d 字" % (lo, hi)) if (lo and hi) else (
        ("不超过 %d 字" % hi) if hi else ("不少于 %d 字" % lo))
    # 长度后处理：用固定标记包裹，使「模型产出」与「系统提醒」可分离 ——
    # 否则提醒文字会被字数判据一起计入（实测 196 字 → 259 字，判据仍 FAIL）。
    # 判据侧 answer_structure.wordcount 会剔除 [[…]] 段后再计数。
    tip = ("\n\n[[SYS-LEN-TIP]]长度提醒：本次实际 %d 字，超出你要求的 %s。"
           "回复中包含不必要的思考过程，请直接给出结论本身（首句即答案），"
           "不要复述问题、不要展示推导与自我对话。[[/SYS-LEN-TIP]]"
           % (n, want))
    return (n, lo or 0, hi or 0, tip)


SKILL_THRESHOLD = float(cfg.get("SKILL_THRESHOLD", "0.5"))
SKILL_EMB_URL = cfg.get("SKILL_EMB_URL", "http://127.0.0.1:8081/v1/embeddings")
# v4.1：删掉写死库口令的兜底（见 config_guard.PLACEHOLDERS）。连不上时不再"悄悄连一个
# 可能不存在的库"，而是显式关闭技能层——注意这同时会关掉 security-compliance 的
# 关键词强制注入，属于安全降级，启动时 config_guard 已打 WARN（prod 档直接拒绝启动）。
SKILL_PG_DSN = cfg.optional("SKILL_PG_DSN")
SKILL_ENABLED = bool(SKILL_PG_DSN)
_SKILL_QUERY_INSTR = "为这个句子生成表示以用于检索相关文章："   # bge 官方检索指令前缀（仅 query 侧）

def _skill_by_name(name):
    """按名字取技能正文（供关键词规则强制注入用）。取不到返回 None。"""
    if not SKILL_ENABLED:
        return None
    try:
        import psycopg2
        conn = psycopg2.connect(SKILL_PG_DSN)
        try:
            cur = conn.cursor()
            cur.execute("SELECT name, body FROM skills WHERE name=%s AND enabled",
                        (name,))
            row = cur.fetchone()
            cur.close()
        finally:
            conn.close()
        return (row[0], row[1]) if row else None
    except Exception as _e:
        print("[skill] 按名取技能失败：", _e)
        return None


def _skill_hit(query: str):
    """返回 (name, body, sim) 或 None。任何异常都吞掉并降级。

    v3.55：新增**关键词规则前置** —— 危险动作类查询（删除/清空/覆盖）因bge 句向量
    偏差，向量 top-1 常是「文档/内容」类技能（实测目标技能排 #5~#16），导致安全指引注不进去。
    故先按关键词规则强制注入（不受阈值约束），未命中才走原向量 top-1 逻辑。
    非对称取舍：危险场景多注入一条安全指引代价≈0，漏注入的代价是模型直接执行破坏性动作。
    """
    if not query.strip():
        return None
    if not SKILL_ENABLED:
        # 技能层未启用（SKILL_PG_DSN 未配置）：跳过检索，省掉一次 bge + pg 往返。
        # 启动日志已告知这会导致安全指引不再强制注入。
        return None

    # ---- ① 关键词规则前置（安全优先） ----
    forced = forced_skills(query)
    if forced:
        hit = _skill_by_name(forced[0][0])
        if hit:
            print("[skill] 关键词规则命中，强制注入：%s（query=%s）" % (hit[0], query[:40]))
            return (hit[0], hit[1], 1.0)   # sim=1.0 表示"规则强制"，跳过阈值判定

    # ---- ② 向量检索（原逻辑） ----
    try:
        import psycopg2
        r = httpx.post(SKILL_EMB_URL,
                       json={"input": _SKILL_QUERY_INSTR + query, "model": "bge"},
                       timeout=10)
        vec = r.json()["data"][0]["embedding"]
        lit = "[" + ",".join("%.6f" % x for x in vec) + "]"
        conn = psycopg2.connect(SKILL_PG_DSN)
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT name, body, 1 - (embedding <=> %s::vector) AS sim "
                "FROM skills WHERE enabled "
                "ORDER BY embedding <=> %s::vector LIMIT 1", (lit, lit))
            row = cur.fetchone()
            cur.close()
        finally:
            conn.close()
        if row and row[2] >= SKILL_THRESHOLD:
            return (row[0], row[1], float(row[2]))
    except Exception as _e:
        print("[skill] 检索失败，降级为无 skill 模式：", _e)
    return None

def _skill_first_query(state) -> str:
    """取第一条用户消息作为检索 query"""
    for m in state["messages"]:
        if getattr(m, "type", "") == "human":
            return str(m.content or "")
    return ""

# ---------------- ReAct 图（骨架与 v1.x 一致） ----------------

PLAN_SYS = (
    "你是任务编排器，采用 ReAct 方式工作。你可以调用工具获取真实结果；"
    "对话历史中包含你之前的规划与工具执行结果。\n"
    "规则：\n"
    "1) 需要真实数据/计算/文件操作/联网获取时，调用合适的工具（一次可并行调用多个）；\n"
    "2) 若已有工具结果足以回答，直接输出最终回答，不要再调用工具；\n"
    f"3) 全程最多申请 {MAX_ROUNDS} 轮工具执行，能合并就合并，避免无意义重复调用；\n"
    "4) 最终回答必须基于工具真实结果，结果异常时如实说明，禁止编造。"
)

def plan(state: AgentState):
    """节点：ReAct 决策——发起工具调用 或 直接给最终回答。
    v2.3：首轮进入时做一次 skill 检索，命中则把 SKILL.md 正文并入本节点系统提示；
    skill_note/skill_meta 存入 state，后续轮直接复用（不再重复检索）。
    v2.6：节点计时写入 AI 消息 additional_kwargs.node_sec（含首轮 skill 检索），供画布时间占比。"""
    _t0 = time.time()
    meta = state.get("skill_meta")
    if meta is None:                       # 首轮：检索一次
        hit = _skill_hit(_skill_first_query(state))
        if hit:
            name, body, sim = hit
            note = (
                f"\n\n# 已命中的技能指引（skill: {name}，语义相似度 {sim:.2f}）\n"
                "以下是完成此类任务的推荐做法，请严格按此指引选择工具、编写代码与保存路径：\n"
                + body + "\n# 指引结束"
            )
            meta = json.dumps({"name": name, "sim": round(sim, 3)}, ensure_ascii=False)
        else:
            note, meta = "", "none"
    else:                                  # 后续轮：复用首轮注入
        note = state.get("skill_note") or ""
    # 长度约束：长度硬约束注入（贴近生成位置；技能文本对长度约束实测无效）
    _first_q = _skill_first_query(state)
    _len_hint = length_constraint_hint(_first_q)
    resp = llm_with_tools.invoke(
        [{"role": "system", "content": PLAN_SYS + note + _len_hint}] + state["messages"])
    try:
        resp.additional_kwargs["node_sec"] = round(time.time() - _t0, 2)
    except Exception:
        pass
    # 长度约束：长度核验 → 超限则**带纠正指令重生成一次**（系统兜底）。
    # 实测三轮：①技能文本约束无效（438→661）②system 提示压不住（仍 195 字）
    #         ③尾部追加提醒只能「告知」不能「修正」→ 故改为重生成，产出干净合规答案。
    # 只在本轮无工具调用（即将结束）时核验；最多重试 1 次，绝不循环。
    if not getattr(resp, "tool_calls", None):
        try:
            _q0 = _first_q
            _txt0 = str(resp.content or "")
            if _q0 and length_constraint_hint(_q0):
                _vd0 = length_verdict(_q0, _txt0)
                if _vd0:
                    _n0, _lo0, _hi0, _tip0 = _vd0
                    _want0 = ("%d-%d 字" % (_lo0, _hi0)) if (_lo0 and _hi0) else (
                        ("不超过 %d 字" % _hi0) if _hi0 else ("不少于 %d 字" % _lo0))
                    _fix_sys = (
                        "你上一版回答写了 %d 字，超出用户要求的 %s。用户只需要最终结果，"
                        "不要任何推导、复述、字数统计或自我对话。\n"
                        "请**只输出最终答案正文**，开头第一个字符就是答案本身，"
                        "总字数严格控制在 %s 之间（不含标点），不得出现任何解释性文字。"
                        % (_n0, _want0, _want0))
                    # 注意：state["messages"] 是 BaseMessage 列表（LangChain 对象），
                    # 不能直接与 dict 列表相加（实测 TypeError: dict + list）。
                    _hist = [{"role": getattr(m, "type", "user"),
                              "content": str(getattr(m, "content", "") or "")}
                             for m in state["messages"]]
                    _resp2 = llm_with_tools.invoke(
                        [{"role": "system", "content": PLAN_SYS + note + _len_hint}]
                        + _hist
                        + [{"role": "user", "content": _fix_sys}])
                    if not getattr(_resp2, "tool_calls", None):
                        _t2 = str(_resp2.content or "")
                        _vd2 = length_verdict(_q0, _t2)
                        try:
                            _resp2.additional_kwargs["node_sec"] = round(time.time() - _t0, 2)
                        except Exception:
                            pass
                        if _vd2:
                            # 重试仍超限：不再兜底，附提醒返回（保底不失控）
                            _fixed = apply_length_verdict(_q0, _t2)
                            resp = AIMessage(content=_fixed,
                                             additional_kwargs=dict(
                                                 getattr(_resp2, "additional_kwargs", {}) or {}))
                        else:
                            print("[length] 重生成后合规（%d 字 → %d 字）"
                                  % (_n0, count_len(_t2)))
                            resp = _resp2
        except Exception as _e:
            print("[length] 重生成兜底异常（降级为不处理）：", _e)
            try:
                _fixed = apply_length_verdict(_skill_first_query(state), str(resp.content or ""))
                if _fixed != str(resp.content or ""):
                    resp = AIMessage(content=_fixed,
                                     additional_kwargs=dict(
                                         getattr(resp, "additional_kwargs", {}) or {}))
            except Exception:
                pass
    if meta != "none" and not state.get("skill_note"):
        return {"skill_note": note, "skill_meta": meta, "messages": [resp]}
    return {"messages": [resp]}

def route_after_plan(state: AgentState):
    last = state["messages"][-1]
    if getattr(last, "tool_calls", None):
        return "execute"
    if not str(last.content or "").strip():     # 空回答兜底（防 END 返回空消息）
        return "answer"
    return END

def tool_rounds(state: AgentState) -> int:
    return sum(1 for m in state["messages"] if getattr(m, "type", "") == "tool")

def route_after_execute(state: AgentState):
    return "plan" if tool_rounds(state) < MAX_ROUNDS else "answer"

def _invoke_tool(fn, args):
    """统一工具调用入口。v2.2：MCP 工具是 async-only（StructuredTool 不支持同步 invoke），
    同步图内用 asyncio.run 桥接（execute 跑在 FastAPI 线程池线程，无线程事件循环，安全）；
    自研同步工具直接走原路径。"""
    if getattr(fn, "coroutine", None) is not None:
        return asyncio.run(fn.ainvoke(args))
    return fn.invoke(args)

def execute(state: AgentState):
    """节点：执行本轮全部工具调用（≤MAX_CALLS_PER_ROUND 个），逐个回填 ToolMessage。
    v2.1 加固：与历史轮完全相同的 (工具, 参数) 拦截不执行，回填提示引导收尾——
    防模型重复调用同一工具死循环（实测 27B 场景暴露）。
    v2.2：MCP 工具经 _invoke_tool 桥接（langgraph 1.x 同步 invoke 不能跑异步节点，实测报错）。"""
    last = state["messages"][-1]
    # v2.1 修复：排除最后一条（当前这条 AI 消息自身），否则首次调用也会被误判为重复
    seen = set()
    for m in state["messages"][:-1]:
        for tc in getattr(m, "tool_calls", None) or []:
            seen.add((tc["name"], json.dumps(tc.get("args", tc.get("arguments", {})), sort_keys=True, ensure_ascii=False)))
    results = []
    for tc in last.tool_calls[:MAX_CALLS_PER_ROUND]:
        key = (tc["name"], json.dumps(tc.get("args", {}), sort_keys=True, ensure_ascii=False))
        if key in seen:
            results.append({"role": "tool", "tool_call_id": tc["id"], "name": tc["name"],
                            "content": "（重复调用拦截：该工具与参数在之前的轮次已执行过，环境未变化时结果不会不同。"
                                       "请立即基于已有结果给出最终回答，不要再调用工具。）"})
            continue
        fn = TOOL_MAP.get(tc["name"])
        _t0 = time.time()                  # v2.6：单工具计时
        if fn is None:
            out = f"未知工具：{tc['name']}（可用：{', '.join(TOOL_MAP)}）"
        else:
            try:
                out = _invoke_tool(fn, tc["args"])
            except Exception as e:
                out = f"工具 {tc['name']} 执行失败：{e}"
        out = str(out)[:6000]                   # 单工具输出截断，防上下文爆掉
        results.append({"role": "tool",
                        "tool_call_id": tc["id"],
                        "name": tc["name"],
                        "content": out,
                        "additional_kwargs": {"node_sec": round(time.time() - _t0, 2)}})
    return {"messages": results}

def _flatten_for_answer(messages):
    """把工具循环历史扁平化成纯对话：AI 的 tool_calls 消息 → 简述文本，
    ToolMessage → user 角色的结果转述。这样 answer 阶段的模型看不到任何
    tool_call 结构，无法模仿输出 <tool_call> 标记（v2.1 实测 27B 暴露的坑）。"""
    out = []
    for m in messages:
        tcs = getattr(m, "tool_calls", None)
        if tcs:
            names = ", ".join(tc["name"] for tc in tcs)
            text = str(m.content or "").strip()
            content = (text + f"\n（随后调用工具：{names}）") if text else f"（调用工具：{names}）"
            out.append({"role": "assistant", "content": content})
        elif getattr(m, "type", "") == "tool":
            out.append({"role": "user",
                        "content": f"工具 {getattr(m, 'name', '')} 执行结果：{m.content}"})
        else:
            out.append(m)
    return out

def apply_length_verdict(query, content):
    """长度约束：对最终回答做长度核验，超限则**追加提醒**（不截断内容）。

    取舍理由（重要，勿改成静默截断）：
      - 截断会产生半句话/半张表，下游消费方（人看、解析、导出）都可能误解；
      - 长度超标是**可观测信号**（判据与前端都应看到），静默修掉等于掩盖问题；
      - 真要强约束应在业务侧（报表模板等）限定，不该在通用对话层粗暴裁剪。
    """
    try:
        vd = length_verdict(query or "", content or "")
        if not vd:
            return content
        n, lo, hi, tip = vd
        return (content or "") + "\n\n" + tip
    except Exception as _e:
        print("[length] 核验异常（降级为不处理）：", _e)
        return content


def answer(state: AgentState):
    """节点：汇总回答——不带工具（防继续调用），强制基于工具结果，不编造。
    v2.1 加固：扁平化历史 + 收尾指令，双保险防模型输出原始 tool_call 标记。
    v2.6：节点计时写入消息 additional_kwargs.node_sec。
    v4.3：XML 工具调用兜底（推理型模型在无工具绑定时会把调用写成文本）。"""
    _t0 = time.time()
    msgs = _flatten_for_answer(state["messages"])
    msgs.append({"role": "user",
                 "content": "工具执行轮次已结束。请立即基于以上工具执行结果给出面向用户的最终回答；"
                            "不要再调用任何工具，不要输出 tool_call 标记。"})
    _sys = {"role": "system",
            "content": "你是汇总者。必须基于对话中的工具执行结果给出最终回答；"
                       "若结果为空、报错或异常，如实向用户说明，禁止编造数值。"
                       "当前你没有任何可用工具，回答必须是给用户看的自然语言文本，"
                       "绝不包含 tool_call / <tool_call> / <function=> 等工具调用标记。"}
    resp = llm.invoke([_sys] + msgs)
    # ---- v4.3：XML 工具调用兜底（20261119 换 model 实测）----
    # your-model-name 等推理型模型在"未绑定工具"的请求下会退回自身原生
    # XML 格式，把工具调用当文本输出；若直接当最终答案交付，等于工具从未执行
    # （TB2 sqlite-db-truncate：旧模型 reward=1 → 新模型 reward=0）。
    # 处理：识别 → 真执行 → 结果回灌再收尾一次；仍泄漏则剥离标记，绝不透给用户。
    try:
        _calls = parse_xml_tool_calls(getattr(resp, "content", "") or "")
        if _calls:
            print("[answer] 检测到 XML 工具调用 %d 个，改为真实执行后重收尾: %s"
                  % (len(_calls), ", ".join(c["name"] for c in _calls)))
            _notes = []
            for _tc in _calls[:MAX_CALLS_PER_ROUND]:
                _fn = TOOL_MAP.get(_tc["name"])
                if _fn is None:
                    _notes.append("[%s] 未知工具（可用：%s）"
                                  % (_tc["name"], ", ".join(TOOL_MAP)))
                    continue
                try:
                    _out = str(_invoke_tool(_fn, _tc["args"]))[:6000]
                except Exception as _e:                  # noqa: BLE001
                    _out = "执行失败：%s" % _e
                _notes.append("[%s] %s" % (_tc["name"], _out))
                print("[answer] 代执行 %s -> %s" % (_tc["name"], str(_out)[:120].replace("\n", " ")))
            msgs = msgs + [{"role": "user",
                            "content": "你上一步输出的工具调用已被系统代为执行，结果如下：\n"
                                       + "\n".join(_notes)
                                       + "\n请只基于这些结果，用自然语言给出最终回答，不要再输出任何工具调用。"}]
            resp = llm.invoke([_sys] + msgs)
            _left = strip_xml_tool_calls(getattr(resp, "content", "") or "")
            if _left != (getattr(resp, "content", "") or ""):
                resp = AIMessage(content=_left or
                                 "任务已执行完毕，但模型未能给出自然语言总结；"
                                 "最后一步工具输出见上，如需细节请查看执行轨迹。",
                                 additional_kwargs=dict(getattr(resp, "additional_kwargs", {}) or {}))
    except Exception as _e:                              # noqa: BLE001
        print("[answer] XML 工具调用兜底异常（降级为原回答）:", _e)
    try:
        resp.additional_kwargs["node_sec"] = round(time.time() - _t0, 2)
    except Exception:
        pass
    # 长度约束：长度核验（超限则在答案末尾追加结构化提醒，不截断）
    try:
        _q0 = _skill_first_query(state)
        _fixed = apply_length_verdict(_q0, str(resp.content or ""))
        if _fixed != str(resp.content or ""):
            resp = AIMessage(content=_fixed,
                             additional_kwargs=dict(getattr(resp, "additional_kwargs", {}) or {}))
    except Exception as _e:
        print("[length] answer 节点核验异常：", _e)
    return {"messages": [resp]}

g = StateGraph(AgentState)
g.add_node("plan", plan)
g.add_node("execute", execute)
g.add_node("answer", answer)
g.add_edge(START, "plan")
g.add_conditional_edges("plan", route_after_plan, {"execute": "execute", "answer": "answer", END: END})
g.add_conditional_edges("execute", route_after_execute, {"plan": "plan", "answer": "answer"})
g.add_edge("answer", END)
graph = g.compile()

