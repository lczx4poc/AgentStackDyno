# HTTP API 参考

**简体中文** ｜ [English](../en/20-api.md)

系统对外提供两个 HTTP 服务：**编排器**（默认 `:8000`）承担 Agent 任务调用，**门户**（默认 `:8200`）
承担管理、跑测与配置。两者都可以脚本化调用，但鉴权方式不同，需要先分清。

## 一、两个服务与端口

| 服务 | 默认端口 | 实现 | 鉴权 | 面向 |
|---|---|---|---|---|
| 编排器 orchestrator | 8000 | FastAPI | `X-Internal-Token` 请求头 | 任务调用（问答 / 工具执行） |
| 门户 portal | 8200 | Python 标准库 `ThreadingHTTPServer` | 会话 Cookie + 验证码登录 | 管理、跑测、配置、知识库 |

> **端口可改**　门户读环境变量 `PORT` 与 `BIND`（默认 `0.0.0.0:8200`）；编排器端口由 systemd 单元与
> 网关路由共同决定，改动需同步 LiteLLM 与门户配置。

## 二、编排器：任务端点

### 2.1 POST /task —— 单次任务

请求体：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `query` | string | 是 | 用户任务原文 |
| `user_id` | string | 否 | 用户标识，默认 `default`；决定工具读写的用户子树 |
| `session_id` | string | 否 | 多轮会话标识；空表示单发（不注入历史、不写回历史） |

请求头：

| 头 | 值 | 说明 |
|---|---|---|
| `Content-Type` | `application/json` | 必填 |
| `X-Internal-Token` | 内部令牌 | **必填**，缺失或错误返回 401 |

```bash
curl -s -X POST http://<orchestrator-host>:8000/task \
  -H "Content-Type: application/json" \
  -H "X-Internal-Token: $AGENTSTACK_INTERNAL_TOKEN" \
  -d '{"query":"计算 173 × 891 并说明用了什么工具","user_id":"demo_001","session_id":"s-001"}'
```

响应：

```json
{
  "thread_id": "demo_001-9f3c1a2b",
  "messages": [
    { "type": "skill", "name": "math-calc", "content": "技能命中：math-calc（语义相似度 0.83），已注入执行指引" },
    { "type": "ai",    "content": "……", "name": "", "node_sec": { "plan": 0.42, "answer": 1.87 } },
    { "type": "tool",  "content": "154143", "name": "run_python", "node_sec": { "execute": 0.63 } },
    { "type": "ai",    "content": "173 × 891 = 154143……", "name": "", "node_sec": { "answer": 1.12 } }
  ]
}
```

字段说明：

| 字段 | 说明 |
|---|---|
| `thread_id` | 本次执行的线程标识，与 Langfuse 的 `trace.session_id` 全等，可直接用于观测侧 join |
| `messages[].type` | `skill` / `ai` / `tool` / `human`；`skill` 仅在本轮有技能命中时作为首条出现 |
| `messages[].content` | 正文。AI 消息已剥离 `<think>` 块；若整段只有思考，会以固定占位说明代替 |
| `messages[].name` | 工具消息携带工具名，便于前端步骤条展示 |
| `messages[].node_sec` | 节点耗时明细（`plan` / `answer` / `execute`），用于定位耗时构成 |
| 历史语义 | 传 `session_id` 时，响应只含**本轮新增**消息（历史前缀已剥掉），结构与单发一致 |

### 2.2 POST /task/stream —— 流式任务（SSE）

同样的请求体与鉴权，响应为 `text/event-stream`，事件依次为：

| 事件 | 载荷 | 说明 |
|---|---|---|
| `start` | `{"thread_id": "..."}` | 流开始 |
| `delta` | `{"text": "..."}` | AI token 增量；`<think>` 块在流中逐段剥离，不会下发给前端 |
| `done` | 与 `/task` 响应同构 | 流结束，携带完整 `messages` |
| `error` | `{"detail": "..."}` | 异常 |

### 2.3 健康检查

| 路径 | 语义 | 用途 |
|---|---|---|
| `GET /health/live` | 进程存活 | 容器 liveness probe、systemd 重启判定 |
| `GET /health/ready` | 依赖就绪（网关、数据库、模型端点可达） | 部署验收、滚动重启的就绪闸 |
| `GET /health` | 汇总视图 | 门户「服务健康状态」与人工排查 |

## 三、门户：管理 API

门户的 API 全部挂在 `/api/` 前缀下，共 97 个路径。下表按功能域分组，列的是最常用的入口；
完整清单可在 `portal/portal_server.py` 中检索 `/api/` 字面量获得。

| 功能域 | 代表端点 | 说明 |
|---|---|---|
| 会话与身份 | `POST /api/auth/csrf`、`POST /api/auth/callback/credentials`、`GET /api/me`、`GET /api/captcha/new` | 验证码登录，写入会话 Cookie |
| 总览 | `GET /api/overview`、`GET /api/state`、`GET /api/series`、`GET /api/home/tests` | 总览页 KPI、节点资源、CPU 趋势 |
| 跑测 | `POST /api/testrun/start`、`GET /api/testrun/state`、`GET /api/testrun/stream`、`GET /api/testrun/reports`、`GET /api/testrun/report` | 发起跑测（全局互斥锁）、SSE 实时监控、报告列表与详情 |
| 测试集管理 | `GET /api/testsuites`、`GET /api/testtasks`、`POST /api/testsets/import`、`POST /api/testsets/dryrun` | 套件与题目增删改、批量导入、单题试跑 |
| 判据与稳定性 | `GET /api/criteria`、`POST /api/criteria/apply`、`GET /api/stability`、`POST /api/stability/state` | 判据起草、三连跑稳定性 |
| 录制与回放 | `POST /api/record`、`GET /api/record/state`、`GET /api/recordings`、`POST /api/publish` | mock 夹具录制、回放状态、发布入库 |
| 模型接入 | `GET /api/settings/models`、`POST /api/settings/models/save`、`POST /api/settings/models/probe`、`POST /api/settings/models/default` | 端点登记、连通性自检、设为默认 |
| 推理模式 | `GET /api/settings/inference`、`POST /api/settings/inference/set` | 真实推理 / mock 切换（有前置健康校验） |
| 技能与用户 | `GET /api/settings/skills`、`POST /api/settings/skills/save`、`GET /api/users`、`POST /api/users/create` | 技能字典、账号管理 |
| 知识库 | `GET /api/kb/list`、`POST /api/kb/ingest`、`POST /api/kb/search`、`POST /api/kb/delete` | 语料摄取、检索、删除 |
| 集群伸缩 | `POST /api/scale/out`、`POST /api/scale/in`、`GET /api/scale/state`、`GET /api/scale/log` | 扩缩容流水线与日志 |
| 运维 | `POST /api/orchestrator/restart`、`POST /api/portal/restart`、`GET /api/version`、`GET /api/log` | 服务重启、版本核对、日志读取 |
| 观测 | `GET /api/obs/llm`、`GET /api/obs/series` | Langfuse 用量与时间序列 |

### 3.1 调用约定

- **鉴权**：除登录相关端点外，均需会话 Cookie（浏览器登录后自动携带）。脚本调用需先 `POST /api/captcha/new`
  取验证码、再 `POST /api/auth/callback/credentials` 换 Cookie。
- **响应**：统一 JSON。成功为业务对象，失败为 `{"error": "..."} ` 或 4xx/5xx 状态码。
- **长任务**：跑测、录制、扩缩容都是异步的，接口只负责触发，进度用对应的 `state` / `stream` 端点轮询或订阅。
- **互斥**：`/api/testrun/start` 有全局锁，同一时刻只允许一个跑测任务，并发触发返回拒绝。

## 四、鉴权与令牌获取

| 令牌 | 落点 | 谁能读 | 用途 |
|---|---|---|---|
| `internal_token` | 集中配置文件 `[orchestrator]` 节 | root（文件 0600） | 编排器 `/task` 与 `/task/stream` |
| 网关主密钥 | 集中配置文件 `[litellm]` 节 | root | 门户调网关、LiteLLM 管理 |
| 门户会话 Cookie | 浏览器 | 登录用户 | 门户 `/api/*` |

> **开源包的默认值不可直接上生产**　配置模板中的 `change_me_*` 与自标注默认值都是占位符。
> 单机装配脚本会在安装时随机生成口令并打印到终端，多机部署需在配置文件里显式填写。
> 详见 [配置参考](22-configuration.md) 与 [安全模型](25-security.md)。

## 五、最小可用调用链

```bash
# 1. 取内部令牌
TOKEN=$(grep -A5 '^\[orchestrator\]' /etc/agentstack/agentstack.conf | grep '^internal_token' | cut -d= -f2- | tr -d ' ')

# 2. 探活
curl -s http://<orchestrator-host>:8000/health/ready

# 3. 发起一次任务
curl -s -X POST http://<orchestrator-host>:8000/task \
  -H "Content-Type: application/json" -H "X-Internal-Token: $TOKEN" \
  -d '{"query":"列出当前工作区的文件","user_id":"ops"}'

# 4. 在 Langfuse 里按 thread_id 查这次 trace
```

---

← [集群伸缩](13-scale.md) ｜ [命令行参考](21-cli.md) →
