# Architecture and Component Contracts

[简体中文](../zh/02-architecture.md) ｜ **English**


> The system consists of three parts: a four-node separated topology, 13 contract-governed components, and a deployment engine. Understand these three and you understand the skeleton of the whole system.

## 1. Four-Node Separated Topology

The typical form of the system is a **four-role separated deployment** (on a single machine the four roles may share a host): orchestration, data, sandbox, and observability are split onto different machines by responsibility, without interfering with one another. The same topology is also the baseline for "single-machine all-in-one" — fill all four roles with the same IP and it becomes a single-machine deployment.

| Node | Role | Hosts | Key ports |
|---|---|---|---|
| `agent-01` | Orchestration plane (orchestrator) | Portal, orchestrator, LiteLLM gateway, bge embedding, NFS server | Portal 8200 · orchestrator 8000 · gateway 4000 · bge 8081 |
| `agent-02` | Data plane (data) | PostgreSQL + pgvector, Redis | PG 5432 · Redis 6379 |
| `agent-02b` | Sandbox plane (sandbox) | Sandbox container pool and execution runner | runner 8100 |
| `agent-03` | Observability plane (observability) | Langfuse v4, Prometheus, Grafana, Locust | Langfuse 3000 · Grafana 3300 · Prom 9090 · Locust 8089 |

> **Environment states** The wizard automatically determines which of three states the environment is in, and the Portal displays a matching badge at the top: **fresh** (bare system, full deployment possible), **deployed** (already deployed, wizard collapsed), **partial** (intermediate state, only a full reset is allowed).

## 2. List of 15 Component Contracts

The system splits all capabilities into **13 components that can be installed and removed independently**, each described by a declarative YAML contract (the contract layer holds 15 YAML files covering these 13 components).

| # | Component | Contents | Current placement | Multi-instance |
|---|---|---|---|---|
| 1 | orchestrator | Orchestrator (LangGraph + taskrun) | agent-01 | reserved |
| 2 | gateway | LiteLLM routing gateway | agent-01 | reserved |
| 3 | portal | Portal + three SSO + test center + reports | agent-01 | no (single point) |
| 4 | sandbox | Code execution sandbox container pool | agent-02b | yes (N instances) |
| 5 | mcp-fs | File system MCP | agent-01 | follows sandbox |
| 6 | evalscope | Evaluation baseline environment (reserved, not enabled) | agent-01 | reserved |
| 7 | datastore | Agent-PG + Redis (with pgvector) | agent-02 | reserved |
| 8 | tracing | Langfuse v4 observability stack (six containers) | agent-03 | reserved |
| 9 | observability | Prometheus + Grafana + cAdvisor | agent-01 + all nodes | cAdvisor required on all nodes |
| 10 | cli | agentstack CLI + taskrun | agent-01 | follows orchestrator |
| 11 | sharedstore | NFS shared storage | server single point | clients mount on all nodes |
| 12 | deploywizard | Deployment wizard frontend (:8300) | same host as Portal | no |
| 13 | knowledge | RAG knowledge base (optional) | same host as gateway | reserved |
| + | mock (optional, new in v3.6) | Mock inference service: fixture script replay (SSE, :9301) for loopback tests | observability node (co-located in all-in-one) | reserved |

> **Semantics of optional components** The `knowledge` and `mock` contracts are marked `optional: true` and are not deployed with the 15 components by default. When `knowledge` is not enabled, retrieval tasks automatically fall back to a lightweight L4 skill form; once enabled they upgrade to real RAG (the model calls `kb_search` on its own). `mock` serves loopback tests only (see [Chapter 5](05-testcenter.md)), is bound to the observability node, and does not affect normal business traffic.

## 3. Component Contract Fields

Each component is described by a declarative YAML file. The contract is the common foundation of the deployment engine and the frontend wizard: the engine installs and removes by contract, and the wizard renders the node × component matrix from the contract and validates it.

```
name: sandbox                # unique component name
version: 1.0.0               # component version
optional: false              # whether the component is optional (true for knowledge)
depends: [sharedstore]       # other components this one depends on
ports: [2222]                # ports in use
healthcheck: "curl -f http://:2222/health"
config_schema: { ... }       # configurable items and defaults (rendered as a form by the frontend)
multi_instance: true         # whether multi-instance scale out is supported
fusion_tags: [gpu-ok]        # fusion deployment tags (which workloads may share a host)
default_placement: worker    # default placement role
destroy: "docker rm -f sandbox-{{ idx }} && rm -rf /workspace"   # uninstall behavior
```

The `destroy` field in the contract is the basis of environment reset — the uninstall behavior is fixed inside the contract so that a reset is always clean and leaves no residue.

## 4. inventory Data Model

`inventory` describes the node × component instance matrix. It is the output of the wizard and the input of the engine. **A single-machine deployment is the special case where all components point at the same node**, so single-machine and arbitrary multi-machine deployments share one entry point.

```
nodes:
  - { name: node-1, ip: 10.0.0.11, role: orchestrator }   # orchestration node (1)
  - { name: node-2, ip: 10.0.0.12, role: worker }         # worker node (N)
placements:
  - { component: orchestrator, node: node-1 }
  - { component: sandbox,      node: node-2, instance: 1 }
  - { component: knowledge,    node: node-1, optional: true }   # optional component
```

> **Two hard rules for all-in-one deployment** ① The **node names of the four roles must differ** (the engine builds a dictionary keyed by node name; duplicate names collapse and roles are lost). ② **None of the four role records may be missing** (the four role bundles do not overlap, totaling 9+1+1+2=13 components; if any role is missing, install reports "required dependency not deployed"). Recommended naming: `allinone-orch / allinone-data / allinone-sb / allinone-obs`.

## 5. Deployment Engine deployctl

The deployment engine turns an inventory into a running environment according to contracts. Its core design is **install / destroy symmetry**: installation records its state at every step, and uninstall rolls back symmetrically along that record.

| Command | Purpose |
|---|---|
| `deployctl plan` | Sort the dependency topology from the inventory and contracts, validate port conflicts and required dependencies |
| `deployctl install` | Install component by component; each step runs `check → run → verify`, idempotent and resumable |
| `deployctl destroy` | Uninstall symmetrically following the contract's destroy behavior |
| `deployctl status` | Show the installation state of each component |
| `deployctl sync-images` | Distribute images and relay them to the local registry |

> **Idempotency** Every install step of the engine decides whether it has already been applied; a second install must print "already satisfied, skipping" for all steps. The decision must be made by **content or directory**, never by global proxies such as "the database is non-empty" or "the file exists" — a trap this project has hit repeatedly.

## 6. Shared Storage, Network, and Credentials

- **Shared storage**: NFS unifies workspace paths across machines and removes directory drift; the server is a single point and all nodes act as clients (`ip == server_ip` is skipped to avoid a self-mount loop).
- **Image source**: all component images are pulled only from the private registry; public network and other online dependencies between nodes are forbidden.
- **Intranet time sync**: chrony provides unified time sync (agent-01 is the server, the rest are clients), with Asia/Shanghai across the cluster.
- **Centralized credentials**: component passwords and keys live in `/etc/agentstack/agentstack.conf` (sections such as `[knowledge] [registry] [langfuse] [litellm]`).
- **Deployment ledger**: `/opt/agentstack/deploy_ledger.json` records "what was installed and where", and is the basis for deciding whether install succeeded.

---

← [Product Positioning and Capability Map](01-overview.md) ｜ [Deployment Guide](03-deploy.md) →
