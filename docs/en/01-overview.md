# Product Positioning and Capability Map

[简体中文](../zh/01-overview.md) ｜ **English**


> Start with the big picture: what AgentStackDyno solves, which parts make up its capabilities, and how its positioning differs from platform-based alternatives.

## 1. Product Positioning

AgentStackDyno is positioned as a **multi-node agent platform for self-hosted enterprise deployments**. Three keywords define it:

| Keyword | Meaning | Resulting requirement |
|---|---|---|
| **Enterprise-grade** | Not a single-machine toy, but a system with separated deployment, observability, rollback, and deliverability | Layered architecture, component contracts, end-to-end trace |
| **Self-hosted** | Data and models stay inside the customer intranet, with zero external network dependency | Offline self-contained deployment payload, intranet image registry, local inference integration |
| **Multi-node** | Orchestration, data, sandbox, and observability can be spread across multiple machines | inventory model, NFS shared storage, cross-node operations |

> **In one sentence** Through a three-tier system of "component contracts + deployment engine + graphical wizard", a complex full-stack agent system becomes a product that **a deployment engineer can install in one pass, operations can reset with one click, and business users can use directly**.

## 2. Problems It Solves

Enterprises that put agents into production usually get stuck on three kinds of problems. AgentStackDyno is designed around exactly these three:

- **"It will not install"** — many components, tangled dependencies, restricted external network. The system ships an offline self-contained deployment payload with images, wheels, and code all embedded; the wizard deploys 15 components in five steps.
- **"No way to tell whether it is good"** — agent quality is hard to quantify. The system includes a 136-task task library (16 of them heavy tasks for stress testing), 16 criteria, and a reproducible baseline (temperature=0), plus a 64-task loopback suite and a mock inference service that can stress the orchestrator's own CPU overhead in isolation.
- **"Once it breaks, there is no way back"** — a corrupted environment is hard to restore. The system offers two reset tiers, L1 lightweight and L2 full; L2 can wipe a machine back to bare metal and redeploy.

## 3. Capability Map

Capabilities are organized along an eight-layer architecture (derived from an enterprise agent layered-architecture methodology) and carried by a four-line separated physical topology.

### 3.1 Eight-Layer Capability Model

| Layer | Responsibility | Implementation in this system |
|---|---|---|
| ① Access and gateway layer | Unified entry, authentication, routing | Portal (portal + SSO passwordless login), deployment wizard |
| ② Orchestration layer (agent kernel) | Task understanding, planning, tool scheduling, answer generation | LangGraph: plan → execute → answer ReAct loop |
| ③ Model access and inference layer | Model routing, multiple upstreams, usage statistics | LiteLLM gateway; external inference `your-model-name` |
| ④ Tool execution and sandbox layer | Code execution, file read/write, isolation | sandbox container pool + mcp-fs; tool registry + bind_tools |
| ⑤ Retrieval and knowledge layer | Document parsing, vector search, knowledge Q&A | knowledge component: kbctl + kb_search (pgvector HNSW) |
| ⑥ Memory and state layer | Session state, business data | PostgreSQL (agentdb / kbdb) + Redis sessions |
| ⑦ Observability layer | Trace, metrics, logs, load testing | Langfuse v4 six containers + Prometheus/Grafana + Locust |
| ⑧ Governance and delivery layer | Deployment, reset, versioning, reports | contract layer + deployctl + wizard + reportgen reports |

### 3.2 Four-Line Separated Topology

The capability layers are a logical view. Physically the system is split into four lines by responsibility, each its own node, without interfering with one another:

- **Orchestration line (agent-01)** — Portal, orchestrator, LiteLLM gateway, bge embedding, NFS server. The "brain" of the system.
- **Data line (agent-02)** — PostgreSQL + pgvector, Redis. Business database agentdb, vector database kbdb, session cache.
- **Sandbox line (agent-02b)** — sandbox container pool and execution runner. Isolated environment for code execution and artifact generation.
- **Observability line (agent-03)** — Langfuse, Prometheus, Grafana, Locust. End-to-end trace and load testing.

## 4. Technology Stack

| Domain | Choice | Notes |
|---|---|---|
| Orchestration framework | LangGraph | Graph nodes plan / execute / answer, synchronous invoke |
| Model gateway | LiteLLM | Unified OpenAI-compatible interface, multi-upstream routing and usage statistics |
| Tool protocol | MCP (stdio) | Five servers: fs / fetch / pg / kb / ssh |
| Vector search | pgvector 0.8.6 (HNSW) | m=16, ef_construction=64, cosine |
| Embedding | bge-small-zh-v1.5 (512 dimensions) | llama-server exposes `/v1/embeddings`, CPU only |
| Database | PostgreSQL + Redis | Business database, vector database, session cache |
| Observability | Langfuse v4.43 + Prometheus + Grafana | events_only mode, end-to-end observation |
| Deployment engine | deployctl (in-house, pure Python) | Drops Ansible; orchestrates components by contract |
| Frontend | Plain vanilla HTML/JS | Portal serves embedded pages from a single service, no frontend framework dependency |

## 5. Current Version Status

- **v4.35**: version this manual was written for
- **10 kinds**: criteria DSL
- **15**: contract-based component provisioning
- **64+16 tasks**: loopback + heavy tasks

- **Documentation version: v4.35** (the version in service when this manual was written) — building on multi-user and isolation in v3.7, v3.8 delivered **cluster elasticity** (placement as a first-class citizen, runtime scale out and scale in on the "Cluster Scaling" page, automatic Portal restart on scaling), a **dashboard-style overview** (sectioned white cards, type-distribution donut, stacked bar chart of test-run results), a **closed observability loop for multi-user** (user count selection → multi-user report view → sandbox container to user mapping), and **task library governance** (120 standing tasks + 16 heavy_tasks, the full library is runnable).
- **Primary metric retained from v3.6: orchestrator CPU ms/request** — measured at two-digit milliseconds in the loopback concurrency tiers and stable across concurrency levels; combined with the "peak-core burst model" (mean and peak differ by 8–15x) for capacity extrapolation.
- Full version history is in `CHANGELOG.md` at the repository root.

## 6. Positioning Difference from Platform-Based Solutions

Early in the project, two combinations were studied in parallel: **combination A = self-built full stack** (this system), and **combination B = built on a platform such as Dify**. The trade-offs between them shaped the design direction of this system:

| Dimension | Self-built full stack (AgentStackDyno) | Platform-based (Dify, etc.) |
|---|---|---|
| Control | Every layer is replaceable, observable, and quantifiable | Constrained by platform boundaries; deep customization is limited |
| Self-hosting | Fully offline and self-contained; data never leaves the intranet | Depends on platform capabilities and version |
| Quantifiability | Ships with task library / criteria / reference tables and can answer "what runs at what scale on which configuration" | Weak testing capability; quantitative evidence must be built in-house |
| Cost | High build and maintenance cost; requires engineering capability | Fast to start; low upfront cost |

> **Note** Combination B (Dify) exists in the project only as a documentation-level comparison; a second environment was never fully deployed. This manual focuses on combination A, AgentStackDyno itself.

---

[Architecture and Component Contracts](02-architecture.md) →
