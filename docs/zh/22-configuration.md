# 配置参考

**简体中文** ｜ [English](../en/22-configuration.md)

系统的集中配置文件是 `/etc/agentstack/agentstack.conf`（模板：`deploy/conf/agentstack.conf.example`）。
组件部署参数只改这一处，工具侧无需改动。文件为 INI 格式，共 16 节，权限应为 `0600`。

> **模板里的尖括号都是占位符**　`<ADMIN_PASSWORD>`、`<PG_PASSWORD>`、`<INTERNAL_TOKEN>` 等在单机装配时由脚本
> 现场随机生成并打印到终端。**不要**把模板值直接带到生产环境。

## 一、节点与连接

### [ssh]

集群内跨节点操作的凭据。

| 键 | 说明 |
|---|---|
| `user` | SSH 账号，默认 `root` |
| `pass` | SSH 口令；多机部署建议改用密钥互信后置空 |
| `port` | SSH 端口，默认 `22` |

### [node.orch] / [node.data] / [node.sandbox] / [node.obs]

四类角色的节点定义。单机部署时四节的 `ip` 全部填 `127.0.0.1`；多机时各自指向真实地址。
**四类角色的节点名必须互不相同**——引擎按节点名构建字典，同名会折叠、角色丢失。

| 键 | 说明 |
|---|---|
| `ip` | 节点地址 |
| `role` | 角色说明（仅注释用途，不参与逻辑） |
| `systemd` | 该节点上由 systemd 托管的单元列表 |
| `containers` | 该节点上应有的容器列表，用于健康盘点 |
| `procs` | 非 systemd 托管的进程特征（形如 `名称\|匹配串\|启动命令`） |
| `health` | 健康探活表达式，形如 `名称:http://...`、`名称:exec:容器 命令` |

`health` 是部署验收与门户健康卡的判据来源，新增组件时同步补一项，否则健康盘点会漏。

## 二、账号与密钥

### [langfuse]

| 键 | 说明 |
|---|---|
| `origin` | Langfuse 访问地址 |
| `sso_email` | 初始管理员账号 |
| `sso_password` | 管理员口令，占位符需替换 |

### [litellm]

| 键 | 说明 |
|---|---|
| `ui_username` | 网关管理台账号 |
| `ui_password` | 管理台口令，占位符需替换 |

### [registry]

私有镜像仓凭据。仓库与单元文件内不得出现明文口令，运行时从本文件读取。

| 键 | 说明 |
|---|---|
| `REGISTRY_USER` | 镜像仓账号 |
| `REGISTRY_PASSWORD` | 镜像仓口令 |

### [orchestrator] 中的密钥项

| 键 | 说明 |
|---|---|
| `openai_api_key` | 网关调用密钥（编排器侧） |
| `internal_token` | `/task` 与 `/task/stream` 的内部令牌，缺失即 401 |
| `langfuse_public_key` / `langfuse_secret_key` | 观测上报凭据 |

## 三、模型与推理

### [orchestrator]

| 键 | 默认 | 说明 |
|---|---|---|
| `openai_api_base` | `http://localhost:4000/v1` | 指向 LiteLLM 网关，**不要**直连模型后端 |
| `model_name` | `agent-main` | 网关别名。换后端模型只改网关映射，此处不动 |
| `pg_dsn` | `postgresql://agent:***@127.0.0.1:5432/agentdb` | 业务库 |
| `skill_pg_dsn` | 同上（`host=...` 形式） | 技能库；与 `pg_dsn` 同库不同写法 |
| `redis_url` | `redis://127.0.0.1:6379/0` | 会话缓存 |
| `sandbox_url` | `http://127.0.0.1:8100/run` | 沙箱执行入口 |
| `langfuse_host` | `http://127.0.0.1:3000` | 观测服务 |
| `inference_mode` | `real` | `real` 真实推理 / `mock` 回放；切换请走门户（有前置健康校验） |
| `inference_mock_base` | `http://127.0.0.1:9301/v1` | mock 服务地址 |

> **别名固定是设计约束**　`model_name` 恒为 `agent-main`。这样换后端模型（本地 vLLM、llama-server、商用 API）
> 只需改网关映射，编排器代码与提示词一概不动。历史上「端点三处不同步」的故障已被别名机制根修。

## 四、知识库 [knowledge]

| 键 | 默认 | 说明 |
|---|---|---|
| `min_score` | `0.35` | 检索命中阈值（余弦相似度） |
| `kb_pg_dsn` | `postgresql://agent:***@127.0.0.1:5432/kbdb` | 向量库连接 |
| `embed_url` | `http://127.0.0.1:8081` | 嵌入服务（llama-server 承载 bge） |
| `doc_formats` | `md,txt,pdf,docx,pptx` | 支持摄取的格式 |
| `chunk_size` | `500` | 分块目标长度（字符） |
| `chunk_overlap` | `64` | 块间重叠 |
| `topk` | `5` | 默认返回条数 |

## 五、沙箱 [sandbox_pool]

| 键 | 默认 | 说明 |
|---|---|---|
| `max_containers` | `8` | 容器池上限，与并发用户数相关 |
| `idle_recycle_sec` | `900` | 空闲回收时间 |
| `cpu_cores` | `2` | 单容器 CPU 配额 |
| `mem_gb` | `2` | 单容器内存配额 |
| `pids_limit` | `256` | 单容器进程数上限 |

重任务类测试（`heavy_tasks`）需要足够的 CPU 配额，否则判据中的时延上限会踩线。

## 六、出口管控 [egress]

沙箱的网络出口策略。

| 键 | 默认 | 说明 |
|---|---|---|
| `mode` | `open` | `open` 无代理可出网；`proxy` 沙箱网络无默认路由，仅出口代理可出公网 |
| `allow_file` | `/etc/agentstack/egress-allow.txt` | 域名白名单，一行一个后缀，支持子域匹配 |
| `proxy_port` | `3128` | 出口代理监听端口 |

> **升级与新建的默认值不同**　存量环境升级默认 `open`（保持现状，不静默打断联网任务）；新装环境由
> `prepare_components.sh` 写成 `proxy`。切换是显式动作，不会自动发生。

## 七、审计与安全

### [audit]

| 键 | 默认 | 说明 |
|---|---|---|
| `spool_dir` | `/var/log/agentstack/audit` | 审计日志落盘目录 |
| `retain_days` | `14` | 保留天数 |
| `fsync` | `1` | 是否每条落盘即同步 |

### [security]

| 键 | 默认 | 说明 |
|---|---|---|
| `ssh_policy` | `enforce` | SSH 运维 MCP 的策略模式 |
| `ssh_rule_packs` | `base,critical_paths,db` | 启用的规则包 |
| `ssh_allow_hosts` | 空 | 允许运维的目标主机白名单，空表示不限制 |

`ssh_policy=enforce` 下，危险命令（删除关键路径、直接操作数据库等）会被拦截并要求显式确认。
详见 [安全模型](25-security.md)。

## 八、版本迁移 [migrate]

| 键 | 默认 | 说明 |
|---|---|---|
| `dir` | `/opt/agentstack/migrations` | schema 版本迁移目录，随部署载荷 `release/migrations` 落盘 |

## 九、观测端口 [tracing]

| 键 | 默认 | 说明 |
|---|---|---|
| `LF_PORT` | `3000` | Langfuse 前端端口，门户据此拼观测链接 |

## 十、改配置的正确姿势

1. **改模板不改活文件**：要长期生效的改动应同时改 `deploy/conf/agentstack.conf.example`，否则下次装配会被覆盖。
2. **改完重启对应服务**：`systemctl restart agent-orchestrator`（编排器）、`agent-portal`（门户）、`agent-litellm`（网关）。门户重启后约 15 秒刷新端点卡片。
3. **改口令走装配脚本**：手工改 `internal_token` 会导致门户与编排器不一致，页面全部 401。重新装配或同步两处。
4. **改完自检**：`python3 -m engine.registry list` 看登记是否一致，门户「服务健康状态」看探活是否全绿。

---

← [命令行参考](21-cli.md) ｜ [测试任务与判据 DSL](23-test-dsl.md) →
