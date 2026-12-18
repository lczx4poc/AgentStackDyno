# AgentStackDyno（开源版）

[English](README.md) ｜ **简体中文**

面向 GPU 服务器交付场景的**多组件 AI Agent 平台**：编排器（LangGraph）+ 网关（LiteLLM）+ 门户（Portal）
+ 沙箱代码执行 + RAG 知识库 + SSH 运维 MCP + 技能系统 + 任务级测试体系（题库 / 判分 / 报告 / mock 回环），
并以「契约 + 部署引擎」实现组件化交付（自包含部署载荷、契约化部署向导、部署期多沙箱、**运行期扩缩容**、
两档环境重置），内置多用户隔离与观测分析栈（Langfuse / Prometheus / Grafana）。

> 本仓库为**源码形态**。LiteLLM / LangGraph / 模型 / 镜像等第三方组件不入库，由 `prepare_components.sh`
> 按精确版本拉取；公网无法稳定下载的两件资产（llama-server 嵌入二进制、bge 嵌入模型）已随包放在 `offline/`
> （见 [THIRD-PARTY.md](THIRD-PARTY.md)）。
>
> **脚本定位**：`prepare_components.sh` / `wizard.py` 面向**单机 all-in-one 全量装配**——核心服务
> （网关 / 编排 / 门户 / 嵌入）、沙箱 Runner、Redis、mock、观测栈（Prometheus / Grafana / Langfuse）、
> Locust 压测台与集群台账；多机 / 集群化部署走部署引擎（`release/deploy_tools/wizard.py`，所需离线资产不在仓）。

---

## 文档

完整文档在中英双语目录下，两棵树文件同名同序，可逐页对照。

| 语言 | 入口 | 覆盖 |
|---|---|---|
| 简体中文 | [docs/zh/README.md](docs/zh/README.md) | 13 章用户指南 + 7 篇开发者参考 |
| English | [docs/en/README.md](docs/en/README.md) | 13 user-guide chapters + 7 developer references |

网页版手册（带侧栏导航）由 Markdown 生成，产物在 `manual/`：中文 `manual/index.html`、
英文 `manual/en/index.html`。**改文档请改 Markdown**，HTML 会在下次构建时被覆盖，
构建方法见 [开发与扩展](docs/zh/24-development.md#文档构建)。

常用直链：

| 想做什么 | 看这篇 |
|---|---|
| 先弄懂这是什么 | [产品定位与能力全景](docs/zh/01-overview.md) |
| 在一台机器上装起来 | [部署指南](docs/zh/03-deploy.md) |
| 自己写测试题 | [测试任务与判据 DSL](docs/zh/23-test-dsl.md) |
| 对接 HTTP 接口 | [HTTP API 参考](docs/zh/20-api.md) |
| 查配置项 | [配置参考](docs/zh/22-configuration.md) |

## 一、组件架构

| 组件 | 目录 | 形态 | 作用 |
|---|---|---|---|
| engine | `engine/` | Python | 部署引擎：读契约 → 规划 placement（组件@节点）→ 分发 → 起服务 → 健康闸 |
| contracts | `contracts/` | YAML ×20 | 组件契约（依赖、产物、健康判据、端口），含 5 份 MCP 服务契约 |
| portal | `portal/` | Python（stdlib http） | Web 门户：总览 / 测试中心 / 智能对话 / 系统配置 / 集群伸缩 / 帮助抽屉 |
| orchestrator | `orchestrator/app/` | Python + LangGraph | Agent 编排：技能检索 → 模型决策 → 工具执行（MCP），SSE 流式输出 |
| gateway（配置） | `deploy/conf/` | LiteLLM | OpenAI 兼容网关，别名 `agent-main` 固定，换后端模型零改编排器 |
| tasks | `tasks/` | Python | 任务级测试：题库 suites、判据 taskrun、报告 reportgen、多用户隔离 |
| mock | `mock/` | Python（stdlib） | 推理 mock 服务（SSE 回放 fixtures），用于回环测试与容量压测 |
| sandbox | `sandbox/` | Python + Docker | 沙箱代码执行（runner 容器内 workdir=`/workspace`，多沙箱轮询） |
| chatui | `chatui/` | 单文件 HTML | 对话界面（步骤条 / 思考过程 / 流程图 / 性能占用可视化） |
| knowledge | `knowledge/` | Python + llama.cpp | RAG：bge 嵌入（llama-server）+ pgvector 检索 |
| sshmcp | `sshmcp/` | Python MCP | SSH 主机凭据与远程运维 MCP server |
| mcpbridge | `mcpbridge/` | Python | 通用 stdio → streamable-http 桥（自注册 + 心跳 + 断连重连） |
| release | `release/` | Python | 部署向导（部署 / 扩缩容 / 重置）与发行物料 |
| 观测模板 | `langfuse/` `prometheus/` | Docker Compose | 观测分析栈模板（Langfuse 全家桶 + Prometheus / Grafana，预置节点与容器看板） |

## 二、目录结构

```
agentstack/
├── README.md  README.zh-CN.md  THIRD-PARTY.md  LICENSE  prepare_components.sh  wizard.py
├── docs/                   # 文档：zh/ 与 en/ 两棵同构树（Markdown 单一源）
├── manual/                 # 网页版手册（构建产物，中英双语）
├── engine/                 # 部署引擎（components/ 内含各组件安装逻辑）
├── contracts/              # 20 份组件契约 YAML
├── portal/                 # 门户（portal_server.py / settings_api.py / aigen.py / criteria.py）
├── orchestrator/app/       # 编排器（graph.py / main.py / skill_setup.py / mcp_config.json）
├── tasks/                  # 测试体系（taskrun.py / reportgen.py / suites/ / tasks/）
├── mock/                   # mock 推理服务 + 回放夹具 + 录制与脱敏工具
├── sandbox/                # 沙箱 runner + Dockerfile
├── chatui/                 # 对话前端（单文件）
├── knowledge/              # kb_search.py / kbctl.py
├── sshmcp/mcp_ssh_session/ # 自研 SSH MCP server 包
├── mcpbridge/              # stdio → streamable-http 通用桥
├── release/                # deploy_tools/wizard.py + conf/ + migrations/
├── langfuse/  prometheus/  # 观测栈 compose 模板（可选）
├── offline/                # 公网难获取的两件离线资产与 MANIFEST
└── deploy/
    ├── conf/agentstack.conf.example   # 集中配置模板（<TOKEN> 占位符需填写）
    ├── systemd/agent-*.service        # 服务单元
    ├── requirements/*.txt             # 四个 venv 的 pip freeze（精确版本）
    └── sql/*-schema.sql               # 数据库表结构（schema-only，无数据）
```

## 三、环境要求（版本必须对齐，否则有依赖问题）

| 依赖 | 版本 | 说明 |
|---|---|---|
| OS | Ubuntu 22.04 | 其余发行版未验证 |
| Python | **3.11.x** | 各 venv 均按 3.11 冻结，3.10 / 3.12 未验证 |
| Docker | ≥ 24 | 含 docker compose（langfuse / prometheus 栈可选） |
| litellm | **1.101.0** | `deploy/requirements/litellm.txt`（全量冻结） |
| langgraph | **1.2.11** | `deploy/requirements/orchestrator.txt`；langchain 1.4.1 / langchain-core 1.6.3 / langchain-openai 1.6.2 |
| openai（py） | 编排器 3.15.0 / litellm 侧 2.54.0 | 两 venv 各自冻结，勿混装 |
| mcp | 编排 1.30.0 / sshmcp 2.2.0 | 同上 |
| fastapi / uvicorn | 0.141.1 / 0.53.0~0.54.0 | |
| psycopg | 3.3.5 | PG16 客户端 |
| PostgreSQL | **pgvector/pgvector:pg16** 镜像 | 内置 vector 扩展，勿用原生 postgres 镜像 |
| llama.cpp server | **0.3.0-dev（x86_64）** | embedding 模式跑 bge；≥0.3.0 带 `--embedding --pooling mean` |
| 嵌入模型 | **BAAI/bge-small-zh-v1.5 的 q8_0 GGUF 量化** | md5 `c6b34e45617a615d177723986a7c12f7`，约 26 MB |
| redis | 7-alpine | langfuse 栈依赖（可选） |

> **为什么全冻结**：编排器同时用到 openai SDK 的 2.x 与 3.x（两个 venv 隔离），mcp 也有 1.x / 2.x 双版本——
> 混装必炸。装错版本的排障成本远高于照着 requirements 装。

## 四、快速开始（单机 all-in-one）

```bash
git clone <本仓库> agentstack && cd agentstack
python3 wizard.py        # 方式一（推荐）：浏览器开 http://<本机>:8300 部署向导
# 方式二（命令行）：sudo bash prepare_components.sh
```

脚本幂等，可重复执行；分阶段：依赖检查 → venv + 精确版本依赖 → PostgreSQL（pgvector）建库导表 →
配置渲染 → systemd 安装 → 服务拉起。

**跑起来最少还需要你准备两样东西**（脚本会引导）：

1. **一个 OpenAI 兼容的推理端点**（`http://<host>:<port>/v1` + api_key + model 名）——编排器按 `agent-main`
   别名调用，后端是什么模型都行（vLLM / llama-server / 商用 API 均可）。**本仓库不预置任何后端模型服务**。
2. **bge 嵌入模型 GGUF 文件**（26 MB）——放到 `models/` 下并核对 md5（脚本内含校验与获取指引）。

装完访问 `http://<主机>:8200`：先在「系统配置 → 模型接入」登记端点并「应用生效」，
再到「测试中心」跑回环套件验证链路。

**另外两件按需准备的事**：

- **沙箱镜像**：`docker build -t agent-sandbox:py311-v25 sandbox/`（预装 numpy / openpyxl / python-docx /
  pypdf / matplotlib，覆盖沙箱 / office / heavy 类任务；不构建则这类任务不可用）。
- **知识库语料**：默认空库，KB 类测试题需先在门户上传自己的语料，否则相关题目会失败。

### 口令与密钥

发行物**不含任何真实口令**。`prepare_components.sh` 安装时随机生成网关主密钥、LiteLLM UI 口令、
`internal_token` 并打印到终端；模板中的 `change_me_*` 与自标注默认值为占位符，生产部署前请全部替换。
详见 [部署指南](docs/zh/03-deploy.md) 与 [安全模型](docs/zh/25-security.md)。

## 五、多机部署与集群弹性

多节点（编排 / 数据 / 沙箱 / 观测分离）由部署向导完成：`python3 release/deploy_tools/wizard.py`
（交互式生成 inventory 与配置，支持部署期多沙箱）。契约里的默认地址写 `127.0.0.1`，多机时在配置中显式覆盖——
**不要改代码里的默认值**（历史教训：默认值内嵌拓扑是定时炸弹）。

支持**运行期集群弹性**（门户「集群伸缩」面板 / 向导同入口）：

- **scale-out**：八步幂等扩容（环境探测 → 依赖补种 → 沙箱镜像分发 → runner 注册 → 配置更新 →
  服务滚动重启 → 健康闸 → 展示刷新）；
- **scale-in**：缩容四护栏（节点排空 → 台账迁移 → 配置收缩 → 残线清理）；
- placement 粒度为**组件@节点**，新旧台账自动迁移。

> **能力边界（如实声明）**：多机部署链路依赖离线资产（wheels、镜像仓快照、组件载荷子包），
> 本源码仓**不包含**这些资产。开源用户的**开箱可用路径是单机 all-in-one**（本文档覆盖）；
> 多机部署需自行准备离线资产后使用向导。详见 [集群伸缩](docs/zh/13-scale.md)。

## 六、测试体系

- 题库在 `tasks/suites/`（10 套件 136 题，含 loopback 回环套件 64 题）：
  `python3 tasks/taskrun.py run --suite loopback --conc 16` 直跑。
- 判据为 16 种 DSL（结构性 / 数值 / 工具轨迹 / 产物校验），全部不依赖模型自述，
  详见 [测试任务与判据 DSL](docs/zh/23-test-dsl.md)。
- 切到 mock 模式（门户「系统配置 → 推理模式」）后测编排器容量：主指标 **编排器 CPU ms/request**，
  不受推理速度干扰。
- 多用户模式（`--vusers`）下 setup 与判据自动落到各虚拟用户工作区；`crossuser_check` 验证隔离性。
- 详见 [测试中心与测试集](docs/zh/05-testcenter.md) 与 [多用户与隔离](docs/zh/12-multiuser.md)。

## 七、开发

```bash
# 全量单元测试
python3 -m unittest discover -s tests/unit -p 'test_*.py'

# 重新生成中英双语网页版手册
python3 docs/build_manual.py
```

扩展点（加组件、加判据、加技能、加 MCP 工具）与提交约定见
[开发与扩展](docs/zh/24-development.md)。

## 八、许可与致谢

自研代码以 Apache-2.0 发布（见 [LICENSE](LICENSE)）；第三方组件清单及各自许可证见
[THIRD-PARTY.md](THIRD-PARTY.md)（含 `release/deploy_tools/vendor/` 内 vendored PyYAML 的来源声明）。
本仓库不含任何模型权重、数据集、密钥与内网拓扑信息。

安全问题请按 [SECURITY.zh-CN.md](SECURITY.zh-CN.md) 的方式私下报告，不要开公开 issue。
