# Cluster Scaling

[简体中文](../zh/13-scale.md) ｜ **English**


> v3.8 rebuilds cluster capabilities around placement (component@node) as a first-class citizen: multiple sandbox nodes can be selected at deployment time, a running cluster can scale out and in online, and every interface adapts to any node count. The number of sandbox nodes is the horizontal scaling axis for user concurrency capacity.

Execution and bookkeeping **component@node** · Scale out **an idempotent eight-step pipeline** · Scale in **four guardrails**

## 1. Capability Overview

| Capability | Content | Entry point |
|---|---|---|
| **Multiple sandboxes at deployment time** | The "Nodes and Roles" step of the wizard assigns the sandbox role to several nodes; the generated inventory contains multiple placement entries (with incrementing instance), the sandbox endpoints in conf are comma-joined automatically, and the orchestrator distributes requests round-robin | Deployment wizard (:8300), step 2 |
| **Runtime scale out** | Idempotent eight-step pipeline: preflight checks → material distribution → NFS data plane → image onboarding → engine installs sandbox → observability onboarding → cluster registration → acceptance read-back | The Cluster Scaling panel on the Deployment and Operations page |
| **Runtime scale in** | Four guardrails: the last endpoint cannot be removed, pool containers are reported, two confirmations are required, and registrations are removed from three places in sync (cluster.json / conf / Prometheus) | Same as above ("Remove from cluster" on a sandbox node row) |
| **Adaptive interfaces** | Architecture diagram node boxes wrap at any line count, call-chain arrows are generated dynamically, service health shows one card per sandbox node, and the overview node cards and trend legends are derived from the topology | Overview / Deployment and Operations page |

## 2. Scale Out: Adding a Sandbox Node

### 01. Prerequisites

- SSH trust from the control node (the orchestration-plane node) to the new node is established (reachable in BatchMode) — without trust the scale-out request is rejected explicitly.
- The new node is on the same segment as the cluster, Docker is in place, and disk space is sufficient (a failed preflight aborts and lists the missing items explicitly).
- Release materials are in place (release/code, conf, wheels, and debs are distributed automatically by the pipeline).

### 02. The Eight-Step Pipeline

| Step | Action | Description |
|---|---|---|
| 1 | Preflight checks | SSH reachability / disk / Docker version |
| 2 | Material distribution | rsync the four release directories to the new node and unpack the engine |
| 3 | NFS data plane | Mount the orchestration-plane node's workspace (persisted in fstab) plus read/write probes |
| 4 | Image onboarding | Declare the cluster registry in daemon.json and pull node-exporter |
| 5 | Component install | mini inventory → engine `install --only sandbox` (including the workspace=NFS health check) |
| 6 | Observability onboarding | node-exporter container plus hot reload of the Prometheus target (SIGHUP, no restart of the observability stack) |
| 7 | Cluster registration | Append the node to cluster.json; append the sandbox endpoint to conf/.env; hot restart of the orchestrator (seconds) |
| 8 | Acceptance read-back | A probe executed through the bridge plus Prometheus up=1; the step is marked successful only if everything passes |

The pipeline is idempotent throughout: any step can be re-run safely. After a successful scale out the new node joins the orchestrator's round-robin immediately, with no further manual steps.

## 3. Scale In: Removing a Sandbox Node

- **The last endpoint cannot be removed**: the cluster must keep at least one sandbox endpoint, and a scale-in request for the final node is rejected outright.
- **Pool container report**: before scaling in, the existing pool containers on that node (the workspaces of unfinished tasks) are listed for evaluation.
- **Two confirmations**: a dialog states the impact (pool containers destroyed, tasks no longer distributed), and two confirmations are required before it runs.
- **Synchronized removal**: the engine uninstalls the sandbox component → the endpoint is removed from cluster.json/conf/.env → the Prometheus target is removed and hot reloaded → NFS is unmounted and fstab is cleaned up.

> **Caution** **Boundaries**: after scale in the node returns to a state equivalent to bare metal (engine materials are kept); to add it back, simply use "Join cluster" (idempotent). Nodes on a different segment are not supported yet (the interface is already reserved).

## 4. Interfaces Under Multiple Topologies

Every interface follows the cluster automatically after scaling (no manual configuration refresh is needed): the architecture diagram on the Deployment and Operations page wraps automatically by node count (4 nodes per row) and draws call-flow arrows dynamically; service health status shows a separate probe card for each sandbox node; and the overview node cards, CPU trend legend, and node table are all derived from cluster.json. The status and logs of scaling tasks are visible live in the Cluster Scaling panel.

---

← [Multi-user and Isolation](12-multiuser.md)
