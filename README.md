# AgentStackDyno (open source)

**English** ｜ [简体中文](README.zh-CN.md)

A **multi-component AI agent platform** built for GPU server delivery: orchestrator (LangGraph) +
gateway (LiteLLM) + portal + sandboxed code execution + RAG knowledge base + SSH operations MCP +
skill system + task-level test framework (task library / scoring / reports / mock loopback), with
componentized delivery through **contracts and a deployment engine** (self-contained deployment payload,
contract-driven deployment wizard, multi-sandbox provisioning, **runtime scale out and in**, two reset
levels), plus multi-user isolation and a full observability stack (Langfuse / Prometheus / Grafana).

> This repository is the **source form**. Third-party components — LiteLLM, LangGraph, models, container
> images — are not vendored; `prepare_components.sh` fetches them at pinned versions. The two assets that
> cannot be downloaded reliably from the public internet (the llama-server embedding binary and the bge
> embedding model) ship in `offline/` (see [THIRD-PARTY.md](THIRD-PARTY.md)).
>
> **Scope of the scripts**: `prepare_components.sh` and `wizard.py` target **single-machine all-in-one
> provisioning** — core services (gateway / orchestrator / portal / embedding), sandbox runner, Redis,
> mock, observability stack (Prometheus / Grafana / Langfuse), Locust load generator and the cluster
> ledger. Multi-machine and clustered deployments go through the deployment engine
> (`release/deploy_tools/wizard.py`); the offline assets it needs are not in this repository.

---

## Documentation

Complete documentation is available in both languages as two mirrored trees with identical file names
and ordering, so any page can be read side by side.

| Language | Entry point | Coverage |
|---|---|---|
| English | [docs/en/README.md](docs/en/README.md) | 13 user-guide chapters + 7 developer references |
| 简体中文 | [docs/zh/README.md](docs/zh/README.md) | 13 章用户指南 + 7 篇开发者参考 |

The browsable HTML manual (with sidebar navigation) is generated from Markdown and lives in `manual/`:
English at `manual/en/index.html`, Chinese at `manual/index.html`. **Edit the Markdown, not the HTML** —
HTML changes are overwritten on the next build. Build instructions are in
[Development and Extension](docs/en/24-development.md#documentation-build).

Direct links to the most-used pages:

| I want to | Read |
|---|---|
| Understand what this is | [Product Positioning and Capability Map](docs/en/01-overview.md) |
| Get it running on one machine | [Deployment Guide](docs/en/03-deploy.md) |
| Write my own test tasks | [Test Task and Criteria DSL](docs/en/23-test-dsl.md) |
| Integrate over HTTP | [HTTP API Reference](docs/en/20-api.md) |
| Look up a config key | [Configuration Reference](docs/en/22-configuration.md) |

## 1. Component architecture

| Component | Directory | Form | Role |
|---|---|---|---|
| engine | `engine/` | Python | Deployment engine: read contracts → plan placement (component@node) → distribute → start services → health gate |
| contracts | `contracts/` | YAML ×20 | Component contracts (dependencies, artifacts, health criteria, ports), including 5 MCP service contracts |
| portal | `portal/` | Python (stdlib http) | Web portal: overview / test center / agent console / settings / cluster scaling / help drawer |
| orchestrator | `orchestrator/app/` | Python + LangGraph | Agent orchestration: skill retrieval → model decision → tool execution over MCP, SSE streaming |
| gateway (config) | `deploy/conf/` | LiteLLM | OpenAI-compatible gateway; alias `agent-main` is fixed so swapping the backend model requires no orchestrator change |
| tasks | `tasks/` | Python | Task-level testing: suites, criteria scoring in taskrun, report generation, multi-user isolation |
| mock | `mock/` | Python (stdlib) | Mock inference service (SSE fixture replay) for loopback testing and capacity benchmarks |
| sandbox | `sandbox/` | Python + Docker | Sandboxed code execution (runner with workdir=`/workspace`, multi-sandbox round robin) |
| chatui | `chatui/` | Single-file HTML | Chat interface (step timeline / reasoning trace / flow graph / resource usage) |
| knowledge | `knowledge/` | Python + llama.cpp | RAG: bge embeddings via llama-server + pgvector retrieval |
| sshmcp | `sshmcp/` | Python MCP | SSH host credentials and remote operations MCP server |
| mcpbridge | `mcpbridge/` | Python | Generic stdio → streamable-http bridge (self-registration, heartbeat, reconnect) |
| release | `release/` | Python | Deployment wizard (deploy / scale / reset) and release materials |
| observability templates | `langfuse/` `prometheus/` | Docker Compose | Observability stack templates (Langfuse suite + Prometheus / Grafana with node and container dashboards) |

## 2. Repository layout

```
agentstack/
├── README.md  README.zh-CN.md  THIRD-PARTY.md  LICENSE  prepare_components.sh  wizard.py
├── docs/                   # documentation: mirrored zh/ and en/ trees (Markdown is the only source)
├── manual/                 # browsable HTML manual (build artifact, bilingual)
├── engine/                 # deployment engine (components/ holds per-component install logic)
├── contracts/              # 20 component contract YAML files
├── portal/                 # portal (portal_server.py / settings_api.py / aigen.py / criteria.py)
├── orchestrator/app/       # orchestrator (graph.py / main.py / skill_setup.py / mcp_config.json)
├── tasks/                  # test framework (taskrun.py / reportgen.py / suites/ / tasks/)
├── mock/                   # mock inference service + replay fixtures + record and sanitize tools
├── sandbox/                # sandbox runner + Dockerfile
├── chatui/                 # chat frontend (single file)
├── knowledge/              # kb_search.py / kbctl.py
├── sshmcp/mcp_ssh_session/ # in-house SSH MCP server package
├── mcpbridge/              # generic stdio → streamable-http bridge
├── release/                # deploy_tools/wizard.py + conf/ + migrations/
├── langfuse/  prometheus/  # observability stack compose templates (optional)
├── offline/                # the two hard-to-fetch offline assets plus MANIFEST
└── deploy/
    ├── conf/agentstack.conf.example   # central config template (<TOKEN> placeholders must be filled)
    ├── systemd/agent-*.service        # service units
    ├── requirements/*.txt             # pip freeze for the four venvs (exact versions)
    └── sql/*-schema.sql               # database schemas (structure only, no data)
```

## 3. Requirements (versions must line up, or dependencies break)

| Dependency | Version | Notes |
|---|---|---|
| OS | Ubuntu 22.04 | Other distributions untested |
| Python | **3.11.x** | Every venv is frozen for 3.11; 3.10 / 3.12 untested |
| Docker | ≥ 24 | With docker compose (langfuse / prometheus stacks optional) |
| litellm | **1.101.0** | `deploy/requirements/litellm.txt` (fully pinned) |
| langgraph | **1.2.11** | `deploy/requirements/orchestrator.txt`; langchain 1.4.1 / langchain-core 1.6.3 / langchain-openai 1.6.2 |
| openai (py) | 3.15.0 in orchestrator / 2.54.0 on the litellm side | Separate venvs, do not mix |
| mcp | 1.30.0 in orchestrator / 2.2.0 in sshmcp | As above |
| fastapi / uvicorn | 0.141.1 / 0.53.0~0.54.0 | |
| psycopg | 3.3.5 | PG16 client |
| PostgreSQL | **pgvector/pgvector:pg16** image | Ships the vector extension; do not use the plain postgres image |
| llama.cpp server | **0.3.0-dev (x86_64)** | Runs bge in embedding mode; 0.3.0+ supports `--embedding --pooling mean` |
| Embedding model | **BAAI/bge-small-zh-v1.5, q8_0 GGUF quantization** | md5 `c6b34e45617a615d177723986a7c12f7`, about 26 MB |
| redis | 7-alpine | Required by the langfuse stack (optional) |

> **Why everything is pinned**: the orchestrator uses both openai SDK 2.x and 3.x (isolated venvs), and
> mcp has 1.x / 2.x variants. Mixing them breaks at import time. The cost of debugging a wrong version is
> far higher than installing from the pinned requirements.

## 4. Quick start (single-machine all-in-one)

```bash
git clone <this-repo> agentstack && cd agentstack
python3 wizard.py        # Option 1 (recommended): open http://<this-host>:8300 for the deployment wizard
# Option 2 (command line): sudo bash prepare_components.sh
```

The script is idempotent and safe to re-run. It runs in stages: dependency check → venvs with pinned
dependencies → PostgreSQL (pgvector) database and schema → config rendering → systemd installation →
service startup.

**Two things you must supply** before it can run (the script walks you through both):

1. **An OpenAI-compatible inference endpoint** (`http://<host>:<port>/v1` plus api_key and model name).
   The orchestrator calls it through the `agent-main` alias, so the backend can be anything — vLLM,
   llama-server, or a commercial API. **This repository ships no model service.**
2. **The bge embedding GGUF file** (26 MB). Put it under `models/` and verify the md5; the script
   includes the check and fetch guidance.

When installation finishes, open `http://<host>:8200`: register the endpoint under **Settings → Model
Access** and click **Apply**, then run the loopback suite in the **Test Center** to verify the chain.

**Two more optional preparations**:

- **Sandbox image**: `docker build -t agent-sandbox:py311-v25 sandbox/`. It preinstalls numpy / openpyxl /
  python-docx / pypdf / matplotlib and covers sandbox, office and heavy task types. Without it, those
  tasks are unavailable.
- **Knowledge corpus**: the knowledge base starts empty. Knowledge-type test tasks need your own corpus
  uploaded through the portal, otherwise they fail by design.

### Credentials and keys

The distribution contains **no real credentials**. `prepare_components.sh` generates the gateway master
key, the LiteLLM UI password and `internal_token` at install time and prints them to the terminal. Values
in the template such as `change_me_*` and the self-labelled defaults are placeholders and must be replaced
before production. See the [Deployment Guide](docs/en/03-deploy.md) and [Security Model](docs/en/25-security.md).

## 5. Multi-machine deployment and cluster elasticity

Multi-node topologies (orchestrator / data / sandbox / observability separated) are handled by the
deployment wizard: `python3 release/deploy_tools/wizard.py`, which generates the inventory and config
interactively and supports multiple sandboxes at provisioning time. Contract defaults point at
`127.0.0.1`; override them in the config for multi-machine setups. **Do not change the defaults in
code** — hardcoding topology into defaults has bitten this project before.

Runtime cluster elasticity is available from the portal **Cluster Scaling** panel or the same wizard:

- **scale out**: an eight-step idempotent pipeline (environment probe → dependency seeding → sandbox
  image distribution → runner registration → config update → rolling restart → health gate → view refresh);
- **scale in**: four guardrails (node drain → ledger migration → config shrink → residual cleanup);
- placement granularity is **component@node**, and old ledgers migrate automatically.

> **Stated limit**: the multi-machine path in the deployment payload depends on offline assets (wheels, an
> image registry snapshot, component sub-packages) that **are not included** in this source repository.
> The **working path for open-source users is single-machine all-in-one**, which this documentation
> covers. Multi-machine deployment requires preparing those offline assets yourself, then using the
> wizard. See [Cluster Scaling](docs/en/13-scale.md).

## 6. Test framework

- Task library lives in `tasks/suites/`: 10 suites, 136 tasks, including a 64-task `loopback` suite.
  Run it directly: `python3 tasks/taskrun.py run --suite loopback --conc 16`.
- Scoring uses 16 criterion kinds in a DSL (structural, numeric, tool trace, artifact checks). None of
  them rely on the model describing its own work. See
  [Test Task and Criteria DSL](docs/en/23-test-dsl.md).
- Switch to mock mode (**Settings → Inference Mode**) to measure orchestrator capacity. The headline
  metric is **orchestrator CPU ms per request**, which is independent of inference speed.
- In multi-user mode (`--vusers`), setup and criteria automatically land in each virtual user's
  workspace; `crossuser_check` verifies isolation.
- See [Test Center and Test Suites](docs/en/05-testcenter.md) and
  [Multi-user and Isolation](docs/en/12-multiuser.md).

## 7. Development

```bash
# Full unit test suite
python3 -m unittest discover -s tests/unit -p 'test_*.py'

# Rebuild the bilingual HTML manual
python3 docs/build_manual.py
```

Extension points (new component, new criterion, new skill, new MCP tool) and commit conventions are in
[Development and Extension](docs/en/24-development.md).

## 8. License and credits

First-party code is released under Apache-2.0 (see [LICENSE](LICENSE)). Third-party components and their
licenses are listed in [THIRD-PARTY.md](THIRD-PARTY.md), including the provenance of the vendored PyYAML
under `release/deploy_tools/vendor/`. This repository contains no model weights, datasets, keys, or
internal network topology.

For security issues, follow [SECURITY.md](SECURITY.md) and report privately rather than opening a public
issue.
