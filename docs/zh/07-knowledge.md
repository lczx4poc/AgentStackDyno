# 知识库

**简体中文** ｜ [English](../en/07-knowledge.md)


> 知识库是企业私有化 Agent 落地的第一高频场景：让模型基于企业自有文档回答，并给出可追溯的来源。

组件名 **knowledge** · 形态 **可选组件** · 向量库 **pgvector HNSW**

## 一、定位与可选语义

知识库以**可选组件**形态接入系统（契约标记 `optional: true`），默认不部署。它有两种互斥不冲突的形态：

| 形态 | 触发条件 | 检索类任务行为 |
|---|---|---|
| 轻量形态 | 未安装 knowledge | 走 L4 Skill 层（bge + pgvector 检索注入），行为与未装时一致 |
| 真 RAG 形态 | 已安装 knowledge | 模型自主调用 `kb_search`，企业文档问答 + 来源引用 |

> **卸载零成本**　卸载知识库不需要修改任何任务定义——两种形态靠「组件是否在场」自动切换。

## 二、RAG 管道

管道分写入与读取两侧，两侧复用同一 embedding 服务与同一向量库，**零新增基础设施**：

解析 → 分块 → 向量化 → 入库（写入侧）

查询向量化 → 相似检索 → 阈值过滤 → 带来源返回（读取侧）

### 2.1 解析层：五格式

| 格式 | 解析器 | 结构信号 | chunk 元数据 |
|---|---|---|---|
| md | 内置逐行解析 | 标题层级、代码块、表格 | heading 章节路径 |
| txt | 内置按空行分段 | 段落边界 | — |
| pdf | pypdf（文本层） | 逐页文本 | page 页码 |
| docx | python-docx | heading 样式层级 | heading 层级 |
| pptx | python-pptx | 每张幻灯片一块 | slide 页码 + 标题 |

> **首批边界**　PDF 仅解析文本层（扫描件需 OCR，首批不承诺）；docx / pptx 内嵌图片中的文字不解析；xlsx 暂不支持。

### 2.2 分块层：标题感知贪心分块

- **标题感知**：md / docx 按标题层级切分，每块携带当前章节路径；pptx 整页一块。
- **窗口 500 字符 + overlap 64 字符**：bge-small-zh 上限 512 token，中文 1 字 ≈ 1 token，留系统余量。
- **字符计量而非 tiktoken**：GPT 词表对中文失真，字符数在中文语料上更稳。
- 参数均可在 `agentstack.conf [knowledge]` 段覆盖，改后 `kbctl rebuild` 强制重灌生效。

### 2.3 向量化与检索

| 项 | 实现 |
|---|---|
| Embedding | bge-small-zh-v1.5（512 维），llama-server `/v1/embeddings`，纯 CPU |
| 向量库 | pgvector 0.8.6，HNSW 索引（m=16, ef_construction=64, cosine） |
| 相似度 | 余弦距离，返回 `1 - distance` 为 score |
| 阈值过滤 | `min_score=0.35`（可调）；低于阈值明示「未找到」，杜绝模型编造 |
| 返回格式 | content + source_path + title + chunk_index + meta |

> **阈值是怎么定的**　依据实测分离度定档：相关查询命中 **0.53~0.68**，无关问题骤降至 **0.25~0.28**，0.35 落在两者之间，能干净分离。

## 三、Portal 知识库页（`/kb`）

| 功能 | 说明 |
|---|---|
| 语义检索测试 | 输入问题即时返回命中块：相关度条、来源（路径 / 标题 / chunk# / 页码 / 章节）、全文预览 |
| 文档列表 | 全部已灌文档：块数 / sha8 / 入库时间 / 路径，支持按路径删除（守卫限 corpus/ 目录） |
| 上传摄取 | 多文件上传（限五格式），服务端 sha256 幂等——重传同文件自动提示跳过 |

页面背后是 4 个 API（`/api/kb/list|search|ingest|delete`），全部经 `kbctl` 子进程执行，与 CLI 完全同源。

## 四、命令行：kbctl

```
V=/opt/agentstack/knowledge/venv/bin/python
K=/opt/agentstack/knowledge/kbctl.py

$V $K ingest /opt/agentstack/knowledge/corpus/ --recursive   # 摄取目录（sha 幂等）
$V $K ingest /path/to/文档.pdf                                # 单文件摄取
$V $K list                                                    # 台账一览
$V $K search "deployctl 有哪些核心原则" -k 3                  # 语义检索
$V $K delete /opt/agentstack/knowledge/corpus/旧文档.md       # 删除（级联清块）
$V $K rebuild                                                 # 强制重灌全部台账文档
```

| 命令 | 语义 | 要点 |
|---|---|---|
| `ingest` | 摄取文件 / 目录 | sha256 未变自动 skip（幂等）；变更即删旧块重插 |
| `delete` | 按路径删文档 | 级联清块，台账同步消失 |
| `rebuild` | 强制重灌全部 | 忽略 sha 跳过——解析 / 分块 / 模型升级后必须能刷全量 |
| `search` | 语义检索 | `-k` 指定条数；`--json` 供程序消费 |

## 五、数据模型

知识库使用独立库 `kbdb`（与业务库 agentdb 平级隔离，destroy 边界清晰）：

```
CREATE TABLE documents (          -- 文档台账（幂等锚点）
  doc_id BIGSERIAL PRIMARY KEY,
  source_path TEXT UNIQUE NOT NULL,
  sha256 CHAR(64) NOT NULL,       -- 内容指纹（变更检测）
  title TEXT, chunk_count INT, ingest_ts TIMESTAMPTZ
);
CREATE TABLE chunks (             -- 向量块（级联删除）
  chunk_id BIGSERIAL PRIMARY KEY,
  doc_id BIGINT REFERENCES documents(doc_id) ON DELETE CASCADE,
  chunk_index INT, content TEXT,
  embedding vector(512), meta JSONB
);
CREATE INDEX idx_chunks_hnsw ON chunks
  USING hnsw (embedding vector_cosine_ops) WITH (m=16, ef_construction=64);
```

## 六、编排链路中的 RAG

知识库装好后，编排链路里的模型**自主决定**何时调用 `kb_search`——直接用自然语言提问即可：

```
curl -s -X POST http://<orchestrator-host>:8000/task -H "Content-Type: application/json" \
  -d '{"query":"根据知识库说明：deployctl 的四条核心原则分别是什么？请给出知识库来源。","user_id":"kb_demo_001"}'
```

自建 RAG 任务的判据约定：query 显式写「查询知识库 / 根据知识库」引导检索；判据必带 `tool_used: mcp_kb*`；知识库未安装的环境该任务入 skip 名单。

---

← [智能对话控制台](06-console.md) ｜ [可观测性](08-observability.md) →
