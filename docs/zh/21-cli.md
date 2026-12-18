# 命令行参考

**简体中文** ｜ [English](../en/21-cli.md)

系统提供六个可独立执行的命令行入口。它们都是纯 Python 脚本，在仓库根目录下用 `python3 <路径>` 调用，
不依赖额外的 CLI 框架。本文按入口分节，逐个说明子命令、参数与典型用法。

| 入口 | 路径 | 职责 |
|---|---|---|
| 测试执行器 | `tasks/taskrun.py` | 列题库、看题目、跑任务、出报告 |
| 知识库工具 | `knowledge/kbctl.py` | 语料摄取、检索、删除、重建索引 |
| 组件注册中心 | `engine/registry.py` | 节点组件登记、心跳、解析、注销 |
| 装配脚本 | `prepare_components.sh` | 单机 all-in-one 全量装配 |
| 部署向导 | `wizard.py`、`release/deploy_tools/wizard.py` | 图形化部署 / 扩缩容 / 重置 |
| mock 工具 | `mock/recorder.py`、`mock/sanitize.py` | 录制回放夹具、检查敏感残留 |

## 一、tasks/taskrun.py

```bash
python3 tasks/taskrun.py <子命令> [参数]
```

| 子命令 | 作用 |
|---|---|
| `list` | 列出题库（可按 `--level` / `--type` 过滤） |
| `show <task_id>` | 打印单题的完整定义（query、判据、setup） |
| `run` | 执行任务并判分，默认自动生成 HTML 报告 |

`run` 的目标选择是三选一：

| 参数 | 含义 |
|---|---|
| `<task_id>`（位置参数） | 只跑这一题 |
| `--task <id>` | 同上，显式写法 |
| `--suite <套件名>` | 跑一个套件（用中文显示名或套件 id） |
| `--all` | 跑全部题库 |

`run` 的执行参数：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--conc <N>` | 1 | 并发数：同一时刻同时执行的任务数 |
| `--vusers <N>` | 0 | 多用户模式：以 `loadtest_1..N` 账号走门户全链路提交，0 为关闭 |
| `--no-report` | 关 | 跳过自动生成 HTML 报告 |

典型用法：

```bash
# 看题库里有哪些套件与题目
python3 tasks/taskrun.py list --level medium

# 单个任务的定义与判据
python3 tasks/taskrun.py show DP-01

# 跑回环套件，16 并发
python3 tasks/taskrun.py run --suite loopback --conc 16

# 跑全部题目，2 个用户分摊，不出报告
python3 tasks/taskrun.py run --all --vusers 2 --no-report
```

> **并发与用户数不是一回事**　`--conc` 控制同一时刻有多少任务在跑；`--vusers` 控制用几个账号把任务分摊开。
> 16 题 + `--vusers 2` = 每人 8 题按序交替；`--conc 1 --vusers 2` = 串行交替而非同时执行。

## 二、knowledge/kbctl.py

```bash
python3 knowledge/kbctl.py <子命令> [参数]
```

| 子命令 | 参数 | 作用 |
|---|---|---|
| `ingest <path...>` | `-r` / `--recursive` 递归目录 | 摄取文档到向量库 |
| `list` | `--json` | 列出已入库文档 |
| `delete <source_path>` | — | 按来源路径删除 |
| `rebuild` | — | 重建向量索引 |
| `search <query>` | `-k <N>` 返回条数、`--json` | 检索并打印命中块 |

```bash
python3 knowledge/kbctl.py ingest ./corpus -r
python3 knowledge/kbctl.py search "报销流程" -k 5
python3 knowledge/kbctl.py list --json
```

> **知识库是可选组件**　契约中标记 `optional: true`，未启用时检索类任务会自动降级为技能轻量形态。
> 启用方法见 [知识库](07-knowledge.md)。

## 三、engine/registry.py

组件注册中心记录「哪个节点上装了哪个组件、端口是多少、是否健康」。

| 子命令 | 作用 |
|---|---|
| `init` | 初始化注册表结构 |
| `register` | 登记一个组件实例 |
| `heartbeat` | 刷新实例心跳 |
| `deregister` | 注销实例 |
| `resolve <组件名>` | 解析组件的可访问地址 |
| `list` | 列出全部登记项 |

```bash
# 注册中心里有没有这台机的登记
python3 -m engine.registry list
# 解析某个组件当前落到哪个地址
python3 -m engine.registry resolve orchestrator
```

## 四、单机装配：prepare_components.sh

```bash
sudo bash prepare_components.sh
```

分阶段执行，可重复调用（幂等）：依赖检查 → venv 与精确版本依赖 → PostgreSQL（pgvector）建库导表 →
配置渲染 → systemd 安装 → 服务拉起。每一步都按「内容 / 目录」判定是否已应用，二次执行输出「已满足，跳过」。

安装过程中会随机生成网关主密钥、LiteLLM UI 口令与 `internal_token` 并打印到终端，请当场记录。

## 五、部署向导

| 入口 | 用途 |
|---|---|
| `python3 wizard.py` | 单机装配的图形化向导，浏览器访问 `:8300` |
| `python3 release/deploy_tools/wizard.py` | 多机部署 / 运行期扩缩容 / 两档重置 |

```bash
# 启动向导（前台）
python3 wizard.py

# 或从发行的 release 目录启动
cd release/deploy_tools && bash start.sh
# 访问：http://<本机IP>:8300/
# 停止：pkill -f deploy_tools/wizard.py
```

向导是**用完即停**的设计：安装过程需要自由停启（L2 全量重置甚至会销毁门户自身），因此不做常驻自启。
若确需常驻，请另建 enabled 单元，并让向导支持幂等重复启动。

## 六、mock 工具

### 6.1 录制：mock/recorder.py

起一个 OpenAI 兼容的代理，把真实推理的请求与响应录成回放夹具。

| 参数 | 说明 |
|---|---|
| `--upstream <url>` | 上游推理端点（`.../v1`） |
| `--port <N>` | 录制代理监听端口 |
| `--outdir <dir>` | 夹具输出目录 |
| `--label <name>` | 夹具标签，进入文件名 |

```bash
python3 -m mock.recorder --upstream http://<model-host>:8001/v1 \
  --port 9399 --outdir ./mock/fixtures --label demo
```

录制前请把编排器的模型端点临时指向录制代理；录制产物中的口令与内网地址会被自动脱敏，
映射关系写入 `mock/mapping.json`。

### 6.2 残留检查：mock/sanitize.py

```bash
# 检查单个文件或整个目录（只读，不修改）
python3 -m mock.sanitize --check mock/fixtures
```

有明文口令残留时退出码为 1，可直接用作录制流水线的门禁。`--limit <N>` 控制每类最多打印几条。

## 七、退出码约定

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 1 | 业务失败（判据不通过、发现残留、参数非法） |
| 2 | 参数解析错误 |

---

← [HTTP API 参考](20-api.md) ｜ [配置参考](22-configuration.md) →
