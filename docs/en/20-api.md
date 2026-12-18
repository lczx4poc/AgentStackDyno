# HTTP API Reference

[简体中文](../zh/20-api.md) ｜ **English**

The system exposes two HTTP services: the **orchestrator** (default `:8000`) handles Agent task calls, and
the **portal** (default `:8200`) handles administration, test runs and configuration. Both can be driven from
scripts, but their authentication schemes differ, so the distinction comes first.

## 1. The Two Services and Their Ports

| Service | Default port | Implementation | Authentication | Used for |
|---|---|---|---|---|
| orchestrator | 8000 | FastAPI | `X-Internal-Token` request header | Task calls (question answering / tool execution) |
| portal | 8200 | Python standard library `ThreadingHTTPServer` | Session cookie + CAPTCHA login | Administration, test runs, configuration, knowledge base |

> **Ports are configurable** The portal reads the `PORT` and `BIND` environment variables (default `0.0.0.0:8200`).
> The orchestrator port is fixed jointly by the systemd unit and the gateway routing, so a change must be mirrored in
> the LiteLLM and portal configuration.

## 2. Orchestrator: Task Endpoints

### 2.1 POST /task — Single Task

Request body:

| Field | Type | Required | Description |
|---|---|---|---|
| `query` | string | yes | Verbatim user task |
| `user_id` | string | no | User identifier, default `default`; determines the user subtree that tools read and write |
| `session_id` | string | no | Multi-turn session identifier; empty means single-shot (no history injected, no history written back) |

Request headers:

| Header | Value | Description |
|---|---|---|
| `Content-Type` | `application/json` | Required |
| `X-Internal-Token` | internal token | **Required**; a missing or wrong value returns 401 |

```bash
curl -s -X POST http://<orchestrator-host>:8000/task \
  -H "Content-Type: application/json" \
  -H "X-Internal-Token: $AGENTSTACK_INTERNAL_TOKEN" \
  -d '{"query":"Compute 173 × 891 and explain which tool you used","user_id":"demo_001","session_id":"s-001"}'
```

Response:

```json
{
  "thread_id": "demo_001-9f3c1a2b",
  "messages": [
    { "type": "skill", "name": "math-calc", "content": "Skill hit: math-calc (semantic similarity 0.83), execution guidance injected" },
    { "type": "ai",    "content": "……", "name": "", "node_sec": { "plan": 0.42, "answer": 1.87 } },
    { "type": "tool",  "content": "154143", "name": "run_python", "node_sec": { "execute": 0.63 } },
    { "type": "ai",    "content": "173 × 891 = 154143……", "name": "", "node_sec": { "answer": 1.12 } }
  ]
}
```

Field reference:

| Field | Description |
|---|---|
| `thread_id` | Thread identifier of this execution; identical to Langfuse `trace.session_id`, so it can be used directly for joins on the observability side |
| `messages[].type` | `skill` / `ai` / `tool` / `human`; `skill` appears as the first entry only when a skill was hit in this turn |
| `messages[].content` | Body text. AI messages have `<think>` blocks stripped; if the whole message is reasoning only, a fixed placeholder statement replaces it |
| `messages[].name` | Tool messages carry the tool name, for the front-end step indicator |
| `messages[].node_sec` | Per-node timing breakdown (`plan` / `answer` / `execute`), for locating where time is spent |
| History semantics | With `session_id`, the response contains only the messages **added in this turn** (the history prefix is stripped), with the same structure as a single-shot call |

### 2.2 POST /task/stream — Streaming Task (SSE)

Same request body and authentication; the response is `text/event-stream`, with events in this order:

| Event | Payload | Description |
|---|---|---|
| `start` | `{"thread_id": "..."}` | Stream opened |
| `delta` | `{"text": "..."}` | AI token delta; `<think>` blocks are stripped incrementally in the stream and never sent to the front end |
| `done` | same shape as the `/task` response | Stream finished, carrying the complete `messages` |
| `error` | `{"detail": "..."}` | Error |

### 2.3 Health Checks

| Path | Meaning | Use |
|---|---|---|
| `GET /health/live` | Process liveness | Container liveness probe, systemd restart decision |
| `GET /health/ready` | Dependencies ready (gateway, database, model endpoint reachable) | Deployment acceptance, readiness gate for rolling restarts |
| `GET /health` | Aggregate view | Portal "service health" and manual inspection |

## 3. Portal: Management API

All portal APIs live under the `/api/` prefix, 97 paths in total. The table below groups them by functional domain
and lists the most frequently used entry points; the full list is obtained by searching for the `/api/` literal in
`portal/portal_server.py`.

| Domain | Representative endpoints | Description |
|---|---|---|
| Session and identity | `POST /api/auth/csrf`, `POST /api/auth/callback/credentials`, `GET /api/me`, `GET /api/captcha/new` | CAPTCHA login, writes the session cookie |
| Overview | `GET /api/overview`, `GET /api/state`, `GET /api/series`, `GET /api/home/tests` | Overview page KPIs, node resources, CPU trend |
| Test run | `POST /api/testrun/start`, `GET /api/testrun/state`, `GET /api/testrun/stream`, `GET /api/testrun/reports`, `GET /api/testrun/report` | Start a test run (global mutex), SSE live monitoring, report list and detail |
| Test suite management | `GET /api/testsuites`, `GET /api/testtasks`, `POST /api/testsets/import`, `POST /api/testsets/dryrun` | Create, update and delete suites and tasks, bulk import, single-task dry run |
| Criteria and stability | `GET /api/criteria`, `POST /api/criteria/apply`, `GET /api/stability`, `POST /api/stability/state` | Criteria drafting, three-run stability |
| Recording and replay | `POST /api/record`, `GET /api/record/state`, `GET /api/recordings`, `POST /api/publish` | Mock fixture recording, replay state, publish to the library |
| Model integration | `GET /api/settings/models`, `POST /api/settings/models/save`, `POST /api/settings/models/probe`, `POST /api/settings/models/default` | Endpoint registration, connectivity self-check, set as default |
| Inference mode | `GET /api/settings/inference`, `POST /api/settings/inference/set` | Real inference / mock switch (guarded by a preceding health check) |
| Skills and users | `GET /api/settings/skills`, `POST /api/settings/skills/save`, `GET /api/users`, `POST /api/users/create` | Skill dictionary, account management |
| Knowledge base | `GET /api/kb/list`, `POST /api/kb/ingest`, `POST /api/kb/search`, `POST /api/kb/delete` | Corpus ingestion, search, deletion |
| Cluster scaling | `POST /api/scale/out`, `POST /api/scale/in`, `GET /api/scale/state`, `GET /api/scale/log` | Scale out and scale in pipeline and logs |
| Operations | `POST /api/orchestrator/restart`, `POST /api/portal/restart`, `GET /api/version`, `GET /api/log` | Service restart, version check, log retrieval |
| Observability | `GET /api/obs/llm`, `GET /api/obs/series` | Langfuse usage and time series |

### 3.1 Calling Conventions

- **Authentication**: Every endpoint except the login-related ones requires a session cookie (sent automatically
  after browser login). A script must first call `POST /api/captcha/new` to fetch a CAPTCHA, then
  `POST /api/auth/callback/credentials` to exchange it for a cookie.
- **Responses**: JSON throughout. Success returns the business object; failure returns `{"error": "..."} ` or a
  4xx/5xx status code.
- **Long-running work**: Test runs, recording and scaling are asynchronous. The endpoint only triggers the operation;
  poll or subscribe to the matching `state` / `stream` endpoint for progress.
- **Mutual exclusion**: `/api/testrun/start` holds a global lock, so only one test run may be active at a time;
  a concurrent trigger is rejected.

## 4. Authentication and Token Retrieval

| Token | Location | Who can read | Use |
|---|---|---|---|
| `internal_token` | central configuration file, `[orchestrator]` section | root (file mode 0600) | orchestrator `/task` and `/task/stream` |
| gateway master key | central configuration file, `[litellm]` section | root | portal calls to the gateway, LiteLLM administration |
| portal session cookie | browser | logged-in user | portal `/api/*` |

> **The open-source defaults are not production-ready** The `change_me_*` values and the self-documented defaults in
> the configuration template are all placeholders. The single-node provisioning script generates secrets at random
> during installation and prints them to the terminal; multi-node deployments must fill them in explicitly in the
> configuration file. See [Configuration Reference](22-configuration.md) and [Security Model](25-security.md).

## 5. Minimal Working Call Chain

```bash
# 1. Fetch the internal token
TOKEN=$(grep -A5 '^\[orchestrator\]' /etc/agentstack/agentstack.conf | grep '^internal_token' | cut -d= -f2- | tr -d ' ')

# 2. Probe liveness
curl -s http://<orchestrator-host>:8000/health/ready

# 3. Issue a task
curl -s -X POST http://<orchestrator-host>:8000/task \
  -H "Content-Type: application/json" -H "X-Internal-Token: $TOKEN" \
  -d '{"query":"List the files in the current workspace","user_id":"ops"}'

# 4. Look up this trace in Langfuse by thread_id
```

---

← [Cluster Scaling](13-scale.md) ｜ [CLI Reference](21-cli.md) →
