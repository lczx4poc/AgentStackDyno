# 开发与扩展

**简体中文** ｜ [English](../en/24-development.md)

本文面向要改代码、加组件或接新工具的开发者。内容包括代码结构、四个扩展点的具体改法、
以及测试与文档的提交约定。

## 一、代码结构

| 目录 | 职责 | 关键文件 |
|---|---|---|
| `engine/` | 部署引擎：读契约 → 规划 placement → 分发 → 起服务 → 健康闸 | `registry.py`（注册中心）、`components/`（各组件安装逻辑） |
| `contracts/` | 组件契约 YAML（20 份，含 5 份 MCP 服务契约） | 每份声明依赖、产物、健康判据、端口 |
| `portal/` | 门户：总览、测试中心、配置、伸缩、帮助 | `portal_server.py`（单文件主体）、`settings_api.py`、`aigen.py`、`criteria.py` |
| `orchestrator/app/` | 编排器：LangGraph 图 + 工具注册 | `graph.py`（plan/execute/answer）、`main.py`（HTTP）、`mcp_config.json` |
| `tasks/` | 任务级测试 | `taskrun.py`（执行与判分）、`reportgen.py`（报告）、`suites/`、`tasks/` |
| `mock/` | 推理 mock 与夹具工具 | `recorder.py`、`sanitize.py`、`server.py`、`fixtures/` |
| `sandbox/` | 沙箱执行器 | `runner.py`、`Dockerfile` |
| `knowledge/` | RAG | `kb_search.py`、`kbctl.py` |
| `sshmcp/mcp_ssh_session/` | SSH 运维 MCP server | 独立的 Python 包 |
| `mcpbridge/` | stdio → streamable-http 通用桥 | `mcp_http_bridge.py` |
| `release/` | 发行与部署工具 | `deploy_tools/wizard.py`、`conf/`、`migrations/` |
| `deploy/` | 装配物料 | `conf/`、`systemd/`、`requirements/`、`sql/` |
| `docs/` | 本目录，Markdown 单一源 | — |
| `manual/` | 网页版手册，**构建产物** | 由 `docs/` 生成，勿手改 |

## 二、扩展点一：新增一个组件

组件由契约描述，引擎按契约安装。加组件不需要改引擎代码。

1. **写契约** `contracts/<name>.yaml`：

```yaml
name: mycomponent
version: 1.0.0
optional: false          # 是否可选组件
service:                 # 服务化交付时的启动信息
  port: 8500
  health: http://127.0.0.1:8500/health
requires: [datastore]    # 必装依赖
artifacts:               # 安装产物落点
  - /opt/agentstack/mycomponent
```

2. **提供装配脚本** `engine/components/<name>.py`，实现 `install()` / `destroy()` 两个对称动作。
   - `install()` 每步都要做「是否已应用」判定，按**内容 / 目录**判，不能用「库非空 / 文件存在」这类全局口径。
   - `destroy()` 严格按 `install()` 记录的状态对称回退。
3. **补给养**：`deploy/conf/agentstack.conf.example` 加对应节点段与 `health` 探活项、
   `deploy/systemd/agent-<name>.service`、`deploy/requirements/` 如需新依赖。
4. **验证**：`python3 -m engine.registry list` 应出现新登记；二次 `install` 应全部输出「已满足，跳过」。

## 三、扩展点二：新增一种判据

判据在三个位置有定义，**必须同步改**，否则会出现「代码支持但界面不认」或反过来的裂缝。

| 位置 | 改什么 |
|---|---|
| `tasks/taskrun.py` | 判分逻辑：`kind == "<新判据>"` 的分支与结果 detail |
| `portal/portal_server.py` | `_TT_KINDS` 白名单：加入新 kind，否则题目编辑器保存时会被丢弃 |
| `portal/criteria.py` | 若希望 AI 出题/判据起草能生成它，补一条规则 |

> **历史故障**　`_tt_normalize` 曾缺 `answer_structure` 分支，导致带结构判据的题目在界面上「编辑保存即失败」，
> 且 `_TT_KINDS` 漏了 `tool_used_any`，新建的 OR 判据会静默退化为 AND。新增判据时三处必须一起过一遍。

加完后补两条测试：一条验证判分正确，一条验证编辑器往返（保存后读回，`kind` 与 `value` 不变）。

## 四、扩展点三：新增一个技能

技能是「执行指引注入」，不是工具。技能命中后，其指引文本会拼进 plan 节点的提示词。

1. 在技能字典里登记：名称、触发描述、指引正文、嵌入向量。
2. 指引正文写**做什么与不做什么**，不要写具体工具调用序列——工具选择由模型决定。
3. 嵌入向量由 `embed_url` 指向的服务生成，更换嵌入模型后需重建全部技能向量。
4. 技能命中率是软指标，判据里只能用 `skill_hit` 且必须 `soft: true`。

技能管理入口在门户「系统配置 → 技能管理」，支持增删改与语义相似度预览。

## 五、扩展点四：新增一个 MCP 工具

工具通过 MCP server 提供，编排器按 `mcp_config.json` 挂接。

1. **写 server**：实现 MCP 协议（stdio 或 streamable-http），注册工具名与入参 schema。
2. **登记**：`orchestrator/app/mcp_config.json` 中加一项，支持三种写法：

```json
{
  "kb":   { "service": "mcp-kb" },                          // 由注册中心解析地址（推荐）
  "fs":   { "url": "http://127.0.0.1:9304/mcp" },           // 直连 HTTP
  "local":{ "command": "python3", "args": ["-m", "x"] }     // stdio 启动
}
```

3. **写契约**：`contracts/mcp-<name>.yaml`，带 `service:` 段，声明端口与健康判据。
4. **验证**：门户「系统配置 → 工具」应看到新工具；`/task` 里模型能选中它。
5. **失败隔离**：单个 MCP 挂接失败不会拖垮编排器，会在启动日志里留 `[mcp] <name> 挂接失败（已隔离）`。
   这是设计行为，不是 bug——但每次出现都该查清原因。

> **工具命名**　工具名是判据的锚点。`tool_used` 里写的是**全名**，改名即等于废掉所有引用它的判据。
> 改名前先全仓搜一遍 `tasks/tasks/`。

## 六、前端改动

门户是单服务内嵌页面，纯 vanilla HTML/JS，无构建步骤。

- 页面模板在 `portal/portal_server.py` 内以字符串形式存在，改完重启 `agent-portal` 生效。
- 静态资源在 `portal/` 下，按目录直接分发。
- 改样式时注意：部分页面有 `data-ver` 属性用于缓存击穿，改版后同步更新。

## 七、测试约定

```bash
# 全量单元测试（unittest，无第三方测试框架依赖）
python3 -m unittest discover -s tests/unit -p 'test_*.py'

# 仅某个模块
python3 -m unittest tests.unit.test_sanitize
```

约定：

- 新增功能必须带单测，**测试数据里不得出现真实口令、真实内网地址**。合成样例即可（如 `P@ss!2026`、`10.0.2.x`）。
- 修 bug 时先补一条能复现的失败测试，再改代码。
- 判据类改动要额外跑一次对应套件，确认没有把既有题目判死。

## 八、文档构建

`docs/` 下的 Markdown 是唯一内容源，`manual/` 的 HTML 由构建脚本生成，**不要手改 HTML**。

```bash
# 重新生成中英双语网页版手册
python3 docs/build_manual.py

# 只构建中文
python3 docs/build_manual.py --lang zh
```

构建脚本做三件事：解析 Markdown → 套用统一版式 → 生成带侧栏导航的静态页面。
中英两棵树一一对应，页面顶部有语言切换入口。

新增一章时：在 `docs/zh/` 与 `docs/en/` 各放一份同名文件，然后在 `docs/build_manual.py`
的章节表里登记，否则不会出现在导航中。

## 九、提交约定

| 项 | 约定 |
|---|---|
| commit 标题 | `<类型>(<范围>): <一句话>`，类型取 `feat` / `fix` / `docs` / `chore` / `refactor` |
| 单次提交范围 | 一个逻辑改动一件事。判据三处同步属同一件事，可合并提交 |
| 提交前 | 跑单测；改到判据的跑一次对应套件 |
| 禁止 | 不要提交 `__pycache__`、`.pyc`、运行时目录（`portal/`、`deploy_jobs/`、`wizard_state/`）、真实凭据 |

---

← [测试任务与判据 DSL](23-test-dsl.md) ｜ [安全模型](25-security.md) →
