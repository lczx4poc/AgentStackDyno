# Knowledge Base

[简体中文](../zh/07-knowledge.md) ｜ **English**


> The knowledge base is the most common first scenario when deploying a private agent in an enterprise: answering from the company's own documents and citing traceable sources.

Component name **knowledge** · Form **optional component** · Vector store **pgvector HNSW**

## 1. Positioning and Optional Semantics

The knowledge base joins the system as an **optional component** (contract flag `optional: true`) and is not deployed by default. It has two forms that are mutually exclusive, so they never conflict:

| Form | Activation condition | Behavior of retrieval tasks |
|---|---|---|
| Lightweight | knowledge not installed | Runs on the L4 skill layer (bge + pgvector retrieval injection); behavior is unchanged from a system without the component |
| True RAG | knowledge installed | The model calls `kb_search` on its own; question answering over enterprise documents with source citations |

> **Zero-cost uninstall** Uninstalling the knowledge base requires no change to any task definition — the two forms switch automatically based on whether the component is present.

## 2. RAG Pipeline

The pipeline has a write side and a read side. Both reuse the same embedding service and the same vector store, so **no new infrastructure is added**:

Parse → chunk → embed → store (write side)

Embed query → similarity search → threshold filter → return with sources (read side)

### 2.1 Parsing Layer: Five Formats

| Format | Parser | Structural signal | Chunk metadata |
|---|---|---|---|
| md | Built-in line-by-line parser | Heading levels, code blocks, tables | heading section path |
| txt | Built-in blank-line splitter | Paragraph boundaries | — |
| pdf | pypdf (text layer) | Text per page | page number |
| docx | python-docx | Heading style levels | heading level |
| pptx | python-pptx | One chunk per slide | slide number + title |

> **Initial scope** PDF parsing covers the text layer only (scanned files need OCR, which the first release does not promise); text inside images embedded in docx / pptx is not parsed; xlsx is not supported yet.

### 2.2 Chunking Layer: Heading-Aware Greedy Chunking

- **Heading-aware**: md / docx files are split along heading levels and each chunk carries its section path; each pptx slide is one chunk.
- **500-character window with 64-character overlap**: bge-small-zh is capped at 512 tokens, one Chinese character is roughly one token, and the remainder is headroom for the system.
- **Character counting instead of tiktoken**: GPT vocabularies misrepresent Chinese, so character counts are more stable on Chinese corpora.
- All parameters can be overridden in the `[knowledge]` section of `agentstack.conf`; after a change, run `kbctl rebuild` to force a full re-ingest.

### 2.3 Embedding and Retrieval

| Item | Implementation |
|---|---|
| Embedding | bge-small-zh-v1.5 (512 dimensions), llama-server `/v1/embeddings`, CPU only |
| Vector store | pgvector 0.8.6 with an HNSW index (m=16, ef_construction=64, cosine) |
| Similarity | Cosine distance; the returned score is `1 - distance` |
| Threshold filter | `min_score=0.35` (adjustable); results below the threshold return an explicit "not found" so the model cannot fabricate an answer |
| Return format | content + source_path + title + chunk_index + meta |

> **How the threshold was chosen** The value comes from measured separation: relevant queries score **0.53~0.68**, unrelated questions drop to **0.25~0.28**, and 0.35 falls between the two bands, which separates them cleanly.

## 3. Portal Knowledge Page (`/kb`)

| Feature | Description |
|---|---|
| Semantic search test | Enter a question and matched chunks come back immediately: relevance bar, source (path / title / chunk# / page / section), full-text preview |
| Document list | Every ingested document: chunk count / sha8 / ingest time / path, with delete by path (guarded to the corpus/ directory) |
| Upload and ingest | Multi-file upload (limited to the five formats); server-side sha256 makes ingest idempotent — re-uploading the same file is reported as skipped |

The page is backed by four APIs (`/api/kb/list|search|ingest|delete`), all of which run `kbctl` as a subprocess and share exactly the same code path as the CLI.

## 4. Command Line: kbctl

```
V=/opt/agentstack/knowledge/venv/bin/python
K=/opt/agentstack/knowledge/kbctl.py

$V $K ingest /opt/agentstack/knowledge/corpus/ --recursive   # ingest a directory (sha-idempotent)
$V $K ingest /path/to/document.pdf                           # ingest a single file
$V $K list                                                   # ledger listing
$V $K search "what are deployctl's core principles" -k 3     # semantic search
$V $K delete /opt/agentstack/knowledge/corpus/old-doc.md     # delete (cascades chunks)
$V $K rebuild                                                # force re-ingest of every ledger document
```

| Command | Purpose | Notes |
|---|---|---|
| `ingest` | Ingest a file or directory | Skips automatically when sha256 is unchanged (idempotent); on change, deletes the old chunks and re-inserts |
| `delete` | Delete a document by path | Cascades to chunks; the ledger entry disappears with them |
| `rebuild` | Force a full re-ingest | Ignores the sha skip — needed to refresh everything after a parser, chunker, or model upgrade |
| `search` | Semantic search | `-k` sets the number of results; `--json` for programmatic consumption |

## 5. Data Model

The knowledge base uses a separate database, `kbdb`, isolated at the same level as the business database agentdb so the destroy boundary stays clean:

```
CREATE TABLE documents (          -- document ledger (idempotency anchor)
  doc_id BIGSERIAL PRIMARY KEY,
  source_path TEXT UNIQUE NOT NULL,
  sha256 CHAR(64) NOT NULL,       -- content fingerprint (change detection)
  title TEXT, chunk_count INT, ingest_ts TIMESTAMPTZ
);
CREATE TABLE chunks (             -- vector chunks (cascade delete)
  chunk_id BIGSERIAL PRIMARY KEY,
  doc_id BIGINT REFERENCES documents(doc_id) ON DELETE CASCADE,
  chunk_index INT, content TEXT,
  embedding vector(512), meta JSONB
);
CREATE INDEX idx_chunks_hnsw ON chunks
  USING hnsw (embedding vector_cosine_ops) WITH (m=16, ef_construction=64);
```

## 6. RAG in the Orchestration Path

Once the knowledge base is installed, the model in the orchestration path **decides for itself** when to call `kb_search` — a natural-language question is all it takes:

```
curl -s -X POST http://<orchestrator-host>:8000/task -H "Content-Type: application/json" \
  -d '{"query":"According to the knowledge base, what are the four core principles of deployctl? Cite the knowledge base sources.","user_id":"kb_demo_001"}'
```

Criteria conventions for custom RAG tasks: the query states "query the knowledge base" or "according to the knowledge base" explicitly to steer retrieval; the criteria must include `tool_used: mcp_kb*`; on environments where the knowledge base is not installed, the task goes on the skip list.

---

← [Agent Console](06-console.md) ｜ [Observability](08-observability.md) →
