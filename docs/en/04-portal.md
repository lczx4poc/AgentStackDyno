# Portal Overview

[简体中文](../zh/04-portal.md) ｜ **English**


> Portal (default `:8200`) is the unified web entry point of the system, organized into seven top-level sections along the user journey.

## 1. Portal Navigation Structure

Portal uses a **left sidebar plus right content** layout. There are seven top-level sections, ordered along the user journey of "deploy → operate → test → converse → observe → configure", of which Deployment & Operations, Test Center, and System Settings have **second-level submenus** (split into dedicated pages since v3.8):

| Top-level section | Submenu | Path | Contents |
|---|---|---|---|
| Overview | — | `/` | Dashboard: KPIs, node resources, test assets and run summary, CPU trend, service health; environment-state badge at the top |
| Deployment & Operations | Deployment & Operations | `/ops` | Environment state card + outbound link to the deployment wizard (standalone service `:8300`) |
| Cluster Scaling | `/cluster-scale` | Runtime scale out and scale in of sandbox nodes (new in v3.8, see [Chapter 9](09-ops.md)) |
| Test Center | Test Wizard | `/testcenter` | Start a test run (concurrency + user count), run monitoring, result reports |
| Test Set Management | `/testsets` | Create, read, update, and delete tasks and suites; JSON/CSV import and export |
| Agent Console | — | `/console` | ChatUI conversation interface (reverse-proxied to the orchestrator) + knowledge base retrieval sidebar |
| Knowledge Base | — | `/kb` | Semantic retrieval testing, document library listing and deletion, upload and ingestion |
| Observability | — | `/obs` | In-page performance curves and live metrics + aggregated entries to Langfuse / Grafana / Prometheus / Locust / LiteLLM |
| System Settings | Model Access | `/settings` | Model access, Portal service operations, host credentials, inference mode (see [Chapter 10](10-settings.md)) |
| Skill Management | `/skills` | Create, read, update, and delete skill entries (dedicated page) |
| User Management | `/users` | User accounts and role management (dedicated page, admin) |

> **The sidebar collapses** Click "Collapse" at the top of the sidebar to reduce it to an icon column (entering the Agent Console collapses it automatically); the collapsed state is remembered in browser localStorage.

## 2. Overview Page in Detail

The overview page is the system's dashboard (fully redesigned in v3.8): one screen answers five questions — is the system healthy? is there enough capacity? what is in the task library? how have test runs performed? are all services alive? Every block is presented as a sectioned white card, and charts show details on hover.

### 2.1 Top KPI Row

| KPI | Meaning | Healthy criterion |
|---|---|---|
| Services online | Services passing health checks / total | Should equal the total (for example 11/11) |
| Nodes online | Reachable nodes / total | Should equal the total (for example 4/4) |
| Running containers | Docker containers across the cluster (deduplicated by IP) | Differs between multi-machine and single-machine forms |
| Cluster average CPU | Mean CPU utilization across nodes | Usually a single-digit percentage when idle |
| Knowledge corpus | Document count / total chunks | 0 when the knowledge base is not installed |

### 2.2 Node Resources (single-line list)

One line per node: name, role badge, IP, mini progress bars for CPU / memory / disk, and container count, fitting all nodes on one screen (a dropdown filter appears above 8 nodes). **Hovering any line** opens a detail card: system load, disk share, and the full container list of that node. This is the fastest way to tell which node is busy.

### 2.3 Test Assets and Run Summary

Two columns in the middle of the page (new in v3.8): the left column, **Test Assets**, shows the total number of tasks in the formal task library, the number of suites, and a **donut chart** of task type distribution (hovering a segment shows that type's task count and share); the right column, **Test Run Summary**, shows the cumulative overall pass rate as a large number, paired with a green/red stacked bar chart of the last 10 test runs (hovering shows the suites and pass details of that run).

### 2.4 CPU Utilization Trend

CPU trend over the last **6 hours** (60-second step), one line per node, with a crosshair and a tooltip of each node's value on hover. Use it to observe load shape — note that agent load often appears as **short spikes** rather than sustained utilization, so the trend chart is better at showing "is anything abnormally sustained", while precise quantification requires the Observability page.

### 2.5 Service Health

Per-service health probing; each card shows the service name, its node, and the probe result (HTTP 200 / TCP OK). The **LLM Inference** card follows the default model endpoint configured in System Settings — it refreshes automatically within about 15 seconds after the endpoint changes, with no restart. This is the first place to look when a component dies.

> **Probes check more than the status code** Health probes add an **identity characteristic check** — the same port may be occupied by another service that also returns 200 (historically Grafana took port 3000 and a Langfuse probe got a false 200). Probes therefore match response header and body characteristics to confirm the target service is really there.

## 3. Environment State Badge

The top of the overview page and the deployment wizard share the same signal source (the wizard's `/api/env`) and show the current environment state:

| State | Meaning | Permitted actions |
|---|---|---|
| fresh | Bare system with no deployment traces | Full deployment wizard available |
| deployed | Deployed with a complete ledger | Normal use; reinstallation requires a reset first |
| partial | Intermediate state (generated but not installed, or residue present) | Full reset only |

## 4. Entering the Feature Pages

- **Test Center** — start test runs, watch the live canvas, read historical reports. Go to [Chapter 5](05-testcenter.md) →
- **Agent Console** — talk to the agent directly, with multi-turn support. Go to [Chapter 6](06-console.md) →
- **Knowledge Base** — upload corpus, run semantic retrieval. Go to [Chapter 7](07-knowledge.md) →
- **Observability** — end-to-end trace and metrics. Go to [Chapter 8](08-observability.md) →
- **System Settings** — model access, inference mode switching. Go to [Chapter 10](10-settings.md) →

---

← [Deployment Guide](03-deploy.md) ｜ [Test Center and Test Suites](05-testcenter.md) →
