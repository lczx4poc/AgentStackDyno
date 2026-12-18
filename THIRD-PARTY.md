# 第三方组件清单（THIRD-PARTY）

本仓库只含自研代码。以下组件需按**精确版本**另行获取；Python 依赖以 `deploy/requirements/*.txt` 的 pip freeze 为准（每组件一份，共 354 项冻结）。

## Python 依赖（pip，按 venv 隔离安装）

| venv | 关键包 == 精确版本 | requirements 文件 | 许可证 |
|---|---|---|---|
| litellm | **litellm==1.101.0**、openai==2.54.0、fastapi==0.141.1、psycopg==3.3.5 | `deploy/requirements/litellm.txt`（148 项） | litellm: MIT |
| orchestrator | **langgraph==1.2.11**、langchain==1.4.1、langchain-core==1.6.3、langchain-openai==1.6.2、openai==3.15.0、mcp==1.30.0 | `deploy/requirements/orchestrator.txt`（92 项） | langchain 系: MIT |
| knowledge | mcp==1.30.0、httpx==0.28.1、uvicorn==0.54.0 | `deploy/requirements/knowledge.txt`（38 项） | MIT/Apache-2.0 混合 |
| sshmcp | mcp==2.2.0（自研包 mcp_ssh_session v0.2.7 已在仓库 `sshmcp/mcp_ssh_session/`，安装时直接拷入 venv site-packages，勿再 pip 安装） | `deploy/requirements/sshmcp.txt`（76 项） | MIT/Apache-2.0 混合 |

⚠️ 编排器与 litellm 两个 venv 的 openai SDK 大版本不同（3.x / 2.x），mcp 也有 1.x / 2.x 之分——**必须按 venv 隔离安装，禁止合并**。

安装源（国内）：`pip install -r xxx.txt -i https://mirrors.aliyun.com/pypi/simple/`

## 随仓库 vendored 的第三方代码

| 代码 | 来源与版本 | 位置 | 许可证 | 说明 |
|---|---|---|---|---|
| PyYAML | PyPI pyyaml（与本仓 requirements 兼容的 6.x 系） | `release/deploy_tools/vendor/yaml/` | MIT（见 PyYAML 上游 LICENSE） | 部署向导 wizard.py 的**零依赖兜底**：系统 python3 无 yaml 时自动生效；系统已装 PyYAML 则优先用系统版。vendored 副本仅作兜底，版本以系统 pip 安装为准 |

## 运行时二进制

| 组件 | 精确版本 | 获取方式 | 许可证 |
|---|---|---|---|
| llama.cpp server | **0.3.0-dev**（x86_64, CPU build, GNU 11.4.0） | [llama.cpp releases](https://github.com/ggml-org/llama.cpp/releases) 自行编译或下载；需支持 `--embedding --pooling mean` | MIT |
| Node.js | **20.x**（prepare_components.sh 自动装到 /opt/node20，或系统自带） | nodejs.org / npmmirror 镜像 | MIT |
| @modelcontextprotocol/server-filesystem（npm） | **2026.8.31** | `npm i -g @modelcontextprotocol/server-filesystem@2026.8.31` | MIT |
| @modelcontextprotocol/server-postgres（npm） | **0.6.2** | `npm i -g @modelcontextprotocol/server-postgres@0.6.2` | MIT |
| mcp-server-fetch（pip，litellm venv） | **2026.8.18** | 已含于 `deploy/requirements/litellm.txt`（mcp-server-fetch==2026.8.18） | MIT |

## 模型

| 模型 | 规格 | 指纹（md5） | 来源 | 许可证 |
|---|---|---|---|---|
| BAAI/bge-small-zh-v1.5 | **q8_0 GGUF 量化**，约 26MB | `c6b34e45617a615d177723986a7c12f7` | HuggingFace / ModelScope 搜索 `bge-small-zh-v1.5 gguf q8_0`（社区量化） | bge 模型 MIT；量化文件遵循其发布页声明 |

> 原始模型：https://huggingface.co/BAAI/bge-small-zh-v1.5 。GGUF 量化版非 BAAI 官方发布，请以 md5 校验为准。

## Docker 镜像

| 镜像 | Tag | 用途 | 许可证 |
|---|---|---|---|
| pgvector/pgvector | **pg16** | 主数据库（内置 vector 扩展，**不可**用原生 postgres 镜像替代） | PostgreSQL License / Apache-2.0 |
| redis | **7-alpine** | langfuse 栈依赖 | RSALv2/SSPLv1（redis 7） |
| langfuse/langfuse | web + worker（与 langfuse-postgres/clickhouse/minio/redis 成套） | 观测分析（可选组件） | langfuse 核心 MIT（部分目录 EE 许可） |
| clickhouse/clickhouse-server | 24.x（compose 模板内置） | langfuse 事件存储 | Apache-2.0 |
| gcr.m.daocloud.io/cadvisor/cadvisor | **v0.52.1** | 容器指标 | Apache-2.0 |
| prom/node-exporter | **v1.8.1** | 主机指标 | Apache-2.0 |
| prom/prometheus + grafana | compose 模板内置 | 观测面板与告警 | Apache-2.0 / AGPL-3.0 |

国内拉取加速：`docker.1ms.run`（如 `docker pull docker.1ms.run/pgvector/pgvector:pg16` 后 retag）。

## 口令与占位符声明

本仓不含任何真实口令。langfuse 栈模板中的 `change_me_langfuse_*` 系列、`Change_Me@2026` 为显式占位符（代码内 fallback 与模板同值，替换时请同步改代码 fallback 或用环境变量覆盖）；`NEXTAUTH_SECRET`/`SALT` 为自标注默认值（字面含 please-change）。`prepare_components.sh` 安装时随机生成网关主密钥、litellm UI 口令、`internal_token`。生产部署前请全部替换（见 `docs/guide/03-deploy.html`）。

## 文档中提到的其他组件

- **evalscope**（Apache-2.0）：基准评测环境，v3.6 起为预留未启用，未打包进发行链，可不安装。
- **τ-bench**：曾规划接入，实际未启用。

## 明确不包含

模型权重、知识库语料（NVIDIA 数据表等第三方文档）、运行数据（reports/workspace）、任何密钥与内网拓扑信息、真实后端 LLM 服务端点。

## 离线打包资产（offline/）

以下资产公网无法稳定获取，随源码包一并分发（详见 `offline/MANIFEST.md`）：

| 资产 | 版本/规格 | 许可说明 |
|---|---|---|
| `llama-server-cpu-v0.3.0` | llama.cpp 0.3.0-dev CPU build 二进制 | MIT（llama.cpp） |
| `bge-small-zh-v1.5-q8_0.gguf` | BAAI bge-small-zh-v1.5，q8_0 量化，md5 c6b34e45…c12f7 | MIT（BGE 模型） |

## 观测栈与压测组件（可选安装，WITH_OBS/WITH_LOCUST 控制）

| 组件 | 版本 | 许可 | 来源 |
|---|---|---|---|
| Prometheus | latest（镜像） | Apache-2.0 | prom/prometheus |
| Grafana | 11.1.0（镜像） | AGPL-3.0 | grafana/grafana |
| Langfuse / Worker / ClickHouse / MinIO | 4 / 25.12 / latest（镜像） | MIT 系 | langfuse/* 等 |
| node_exporter | 系统源 prometheus-node-exporter | Apache-2.0 | Ubuntu apt |
| Locust | >=2.20,<3（pip） | MIT | PyPI |
| Redis | 系统源 redis-server | BSD | Ubuntu apt |
