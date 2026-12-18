# 架构与组件契约

**简体中文** ｜ [English](../en/02-architecture.md)


> 系统由「四节点分离拓扑 + 13 个契约组件 + 部署引擎」三部分构成。理解这三者，就理解了整个系统的骨架。

## 一、四节点分离拓扑

系统的典型形态是**四角色分离部署**（单机时四角色可同机）：按职责把编排、数据、沙箱、观测拆到不同机器，互不干扰。这套拓扑同时也是「单机 all-in-one」的基准形态——把四类角色填成同一 IP，即变成单机部署。

| 节点 | 角色 | 承载 | 关键端口 |
|---|---|---|---|
| `agent-01` | 编排面（orchestrator） | Portal、编排器、LiteLLM 网关、bge embedding、NFS 服务端 | Portal 8200 · 编排 8000 · 网关 4000 · bge 8081 |
| `agent-02` | 数据面（data） | PostgreSQL + pgvector、Redis | PG 5432 · Redis 6379 |
| `agent-02b` | 沙箱面（sandbox） | 沙箱容器池与执行 runner | runner 8100 |
| `agent-03` | 观测面（observability） | Langfuse v4、Prometheus、Grafana、Locust | Langfuse 3000 · Grafana 3300 · Prom 9090 · Locust 8089 |

> **环境三态**　向导会自动判别当前环境属于三种状态之一，Portal 顶部同步展示徽标：  **fresh**（裸系统，可全新部署）、**deployed**（已部署，向导折叠）、**partial**（中间态，仅放行全量重置）。

## 二、15 组件契约清单

系统把全部能力拆成 **13 个可独立安装 / 卸载的组件**，每个组件由一份声明式 YAML 契约描述（契约层共 15 份 YAML，覆盖这 13 个组件）。

| # | 组件 | 内容 | 现役落位 | 多实例 |
|---|---|---|---|---|
| 1 | orchestrator | 编排器（LangGraph + taskrun） | agent-01 | 预留 |
| 2 | gateway | LiteLLM 路由网关 | agent-01 | 预留 |
| 3 | portal | 门户 + 三 SSO + 测试中心 + 报告 | agent-01 | 否（单点） |
| 4 | sandbox | 代码执行沙箱容器池 | agent-02b | 是（N 个） |
| 5 | mcp-fs | 文件系统 MCP | agent-01 | 随沙箱 |
| 6 | evalscope | 评测基准环境（预留，未启用） | agent-01 | 预留 |
| 7 | datastore | agent-PG + Redis（含 pgvector） | agent-02 | 预留 |
| 8 | tracing | Langfuse v4 观测栈（六容器） | agent-03 | 预留 |
| 9 | observability | Prometheus + Grafana + cAdvisor | agent-01 + 全节点 | cAdvisor 全节点必装 |
| 10 | cli | agentstack CLI + taskrun | agent-01 | 随编排器 |
| 11 | sharedstore | NFS 共享存储 | server 单点 | 客户端全节点挂载 |
| 12 | deploywizard | 部署向导前端（:8300） | 与 Portal 同机 | 否 |
| 13 | knowledge | RAG 知识库（可选） | 与 gateway 同机 | 预留 |
| + | mock（可选，v3.6 新增） | 模拟推理服务：fixture 剧本回放（SSE，:9301），供回环测试 | 观测节点（all-in-one 时合设） | 预留 |

> **可选组件语义**　`knowledge` 与 `mock` 契约标记 `optional: true`，默认不随 15 组件部署。`knowledge` 未启用时检索类任务自动走 L4 Skill 轻量形态，启用后升级为真 RAG（模型自主调用 `kb_search`）；`mock` 为回环测试专用（见 [第 5 章](05-testcenter.md)），绑定观测节点，正常业务流量不受影响。

## 三、组件契约字段

每个组件以一份 YAML 声明式描述。契约是部署引擎与前端向导的共同地基：引擎按契约安装卸载，向导按契约渲染节点×组件矩阵并做合法性校验。

```
name: sandbox                # 组件唯一名
version: 1.0.0               # 组件版本
optional: false              # 是否可选组件（knowledge 为 true）
depends: [sharedstore]       # 依赖的其他组件
ports: [2222]                # 占用端口
healthcheck: "curl -f http://:2222/health"
config_schema: { ... }       # 可配置项与默认值（供前端渲染表单）
multi_instance: true         # 是否支持多实例扩容
fusion_tags: [gpu-ok]        # 融合部署标签（可与哪些负载同机）
default_placement: worker    # 默认落位角色
destroy: "docker rm -f sandbox-{{ idx }} && rm -rf /workspace"   # 卸载行为
```

契约中的 `destroy` 字段是「环境重置」的依据——卸载行为在契约里写死，保证重置可做干净、无残留。

## 四、inventory 数据模型

`inventory` 描述「节点 × 组件实例」矩阵，是向导的输出、引擎的输入。**单机部署即所有组件指向同一节点的特例**，因此「单机与任意多机」共用同一入口。

```
nodes:
  - { name: node-1, ip: 10.0.0.11, role: orchestrator }   # 编排节点（1 个）
  - { name: node-2, ip: 10.0.0.12, role: worker }         # 工作节点（N 个）
placements:
  - { component: orchestrator, node: node-1 }
  - { component: sandbox,      node: node-2, instance: 1 }
  - { component: knowledge,    node: node-1, optional: true }   # 可选组件
```

> **all-in-one 单机部署的两条硬规则**　① 四类角色的**节点名必须互不相同**（引擎按节点名构建字典，同名会折叠，角色丢失）；  ② **四类角色记录缺一不可**（四角色套餐互不重叠，合计 9+1+1+2=13 个组件，缺任一角色则 install 报「必装依赖未部署」）。  推荐命名：`allinone-orch / allinone-data / allinone-sb / allinone-obs`。

## 五、部署引擎 deployctl

部署引擎按契约把 inventory 落地为运行环境。核心设计是 **install / destroy 双向对称**：安装全程记录状态，卸载按记录对称回退。

| 命令 | 作用 |
|---|---|
| `deployctl plan` | 按 inventory 与契约做依赖拓扑排序、端口冲突校验、必装依赖校验 |
| `deployctl install` | 逐组件安装；每步 `check → run → 复查`，幂等可续跑 |
| `deployctl destroy` | 按契约的 destroy 行为对称卸载 |
| `deployctl status` | 查看各组件安装状态 |
| `deployctl sync-images` | 镜像分发与本地 registry 中继 |

> **幂等性**　引擎的每个安装步都做「是否已应用」判定，二次 install 应全部输出「已满足，跳过」。判定必须按**内容 / 目录**判定，不能用「库非空 / 文件存在」这类全局口径——这是项目历史上踩过多次的坑。

## 六、共享存储、网络与凭据

- **共享存储**：引入 NFS 统一多机 workspace 路径，解决目录漂移；server 单点，客户端全节点挂载（`ip == server_ip` 时跳过，避免自挂载成环）。
- **镜像来源**：全部组件镜像只从私有镜像仓拉取，禁公网 / 其他节点在线依赖。
- **内网对时**：chrony 统一对时（agent-01 为服务端，其余为客户端），全集群 Asia/Shanghai。
- **凭据集中**：组件口令与密钥集中于 `/etc/agentstack/agentstack.conf`（分 `[knowledge] [registry] [langfuse] [litellm]` 等段）。
- **部署台账**：`/opt/agentstack/deploy_ledger.json` 记录「装了什么、装在哪」，是判定 install 是否成功的依据。

---

← [产品定位与能力全景](01-overview.md) ｜ [部署指南](03-deploy.md) →
