# Observability

[简体中文](../zh/08-observability.md) ｜ **English**


> Observability is the precondition for shipping with confidence: every task invocation must be traceable through its chain, and every performance conclusion must be backed by data.

## 1. Observability and Analysis Page (`/obs`)

Since v3.8 the observability and analysis page is **no longer a plain collection of entry links**: it renders the core performance curves and live metric cards inline, while the five external observability entries are still aggregated on the page and support **single sign-on with no separate login**.

| In-page block (new in v3.8) | Content |
|---|---|
| Node-level curves | CPU / memory utilization per node for the last 6 hours at 60-second steps; hovering shows a crosshair with the value of every node |
| Container-level curves | CPU / memory aggregated by container name (source cAdvisor); a heavy task run shows the sandbox container CPU spike directly |
| Sandbox container to user card | Lists the user containers (sandbox-u<account>) on each sandbox node with their state in real time — a direct readout for multi-user test runs |
| LiteLLM metric card | Request volume / token usage / average latency for the last 24 hours (hourly curve plus per-model breakdown); data comes from the gateway SpendLogs database |
| Langfuse metric card | Trace ingestion status and whether traces are persisted (ClickHouse) |

| Entry | Purpose | Login method |
|---|---|---|
| Langfuse Dashboard | Call-chain tracing, cost and latency analysis | Single sign-on, no separate login |
| Grafana | Dashboards for host and business metrics | Proxy authentication, no separate login |
| Prometheus | Raw metric data and alerting rules | Opens directly |
| Locust | Launching load tests and live RPS monitoring | Opens directly |
| LiteLLM gateway | Model routing and usage statistics UI | Single sign-on, no separate login |

> **Entry health lives in the overview** Live health for every observability entry is shown in the "Service Health" area of the **Overview** page; the observability and analysis page only aggregates the entries.

## 2. Langfuse Full-Chain Tracing

Langfuse v4 is deployed as six containers and is the trace hub of the system. Every task invocation produces one trace that can be drilled down to each node and each tool call.

| Item | Description |
|---|---|
| Deployment form | Six-container stack (web / worker / clickhouse / minio / redis / postgres) |
| Run mode | events_only (the traces endpoint has been removed) |
| Querying traces | `GET /api/public/v2/observations?name=xxx` |
| Typical use | Inspecting the messages array of a conversation turn, tool arguments and their hit results, and the latency of each node |

> **A shortcut for debugging multi-turn conversations** Look directly in Langfuse at whether the `messages` array of the second request contains the content of the first turn — this is the fastest evidence chain for locating "is multi-turn memory working".

## 3. Report System (reportgen)

A report is generated automatically when a test run finishes. The report engine produces a seven-chapter HTML report covering the run overview, per-task detail, criteria results, timing, and tool call statistics.

| Item | Description |
|---|---|
| Report form | Seven-chapter HTML report, viewable directly in a browser |
| Access path | The unified list in the report center (an anchor inside the Test Center page); no more jumping to a bare page |
| Collected content | llm / tool / turns timing, per-criterion results, CPU / token feedback |
| Report isolation | Mock reports carry an `inference_mode` field and use a separate report type and title |
| v3.6 metrics section (new) | Loopback reports additionally contain a "process-level CPU and replay statistics" section: per-process CPU samples for the orchestrator and the gateway (average cores / peak cores), the primary metric `cpu_ms_per_request`, the LLM request count, the composition of replay hits, and the top 3 long-tail tasks; the section is rendered incrementally, so existing chapter numbers do not move |
| Multi-user execution view (v3.8) | When a user count greater than 1 is selected for a test run, the report appends a "multi-user execution view" section: task count / passed / pass rate / average latency per loadtest account |

> **Mock and real baselines must stay in separate columns** Under mock inference the pass rate is always 100%, and mixing it into an official baseline destroys that baseline's credibility. Reports therefore isolate mock data **at the physical layer** (separate field plus separate title) rather than relying on user discipline. Since the mock inference service arrived in v3.6, the real capability baseline and the mock determinism baseline are reported as two separate sets of metrics.

## 4. Metric Collection

The system collects multi-dimensional metrics during test runs and load tests to answer capacity questions such as "how many cores are needed":

| Category | Metrics |
|---|---|
| CPU | CPU % of each process tier, whole-machine CPU, peak / average core count, CPU ms/request |
| System | load, context switches, GC count and duration, event loop delay (asyncio lag) |
| Data plane | Active PG connections, request queue depth |
| Inference plane | Cumulative LLM wait time, token throughput, node_sec inference time |
| Sandbox plane (v3.8) | Container-level CPU / memory (cAdvisor, including sandbox-u* user containers) |

> **Do not size CPU from averages** Agent load is **bursty** (measured average 0.21 cores, peak 7.99 cores, a factor of 38). Use a concurrency-independent quantity such as total CPU divided by request count (CPU ms/request), and report both the average and the peak.

## 5. Load Testing (Locust / v29_bench)

The system includes graduated load testing to produce reference conclusions about what scale a given configuration can carry:

- **Locust**: launches load tests and monitors RPS live.
- **v29_bench**: task-level graduated profiling that yields the knee point and a capacity formula.
- Historical result: in a multi-node environment the knee point is about **8 concurrent** tasks (roughly 0.35 task/s sustained, P95 about 24s).

---

← [Knowledge Base](07-knowledge.md) ｜ [Operations](09-ops.md) →
