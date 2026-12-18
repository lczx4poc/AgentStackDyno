# Configuration Reference

[简体中文](../zh/22-configuration.md) ｜ **English**

The central configuration file is `/etc/agentstack/agentstack.conf` (template:
`deploy/conf/agentstack.conf.example`). Component deployment parameters are changed only here; the tooling side
requires no edits. The file is INI format, has 16 sections, and should have mode `0600`.

> **Every angle-bracket value in the template is a placeholder** `<ADMIN_PASSWORD>`, `<PG_PASSWORD>`,
> `<INTERNAL_TOKEN>` and the like are generated at random on site by the provisioning script and printed to the
> terminal. Do **not** carry template values into production.

## 1. Nodes and Connections

### [ssh]

Credentials for cross-node operations inside the cluster.

| Key | Description |
|---|---|
| `user` | SSH account, default `root` |
| `pass` | SSH password; for multi-node deployments, prefer key-based trust and leave this empty |
| `port` | SSH port, default `22` |

### [node.orch] / [node.data] / [node.sandbox] / [node.obs]

Node definitions for the four role types. In a single-node deployment all four sections set `ip` to `127.0.0.1`;
in a multi-node deployment each points at its real address.
**Node names must be distinct across the four roles** — the engine builds a dictionary keyed by node name, so
identical names collapse entries and roles are lost.

| Key | Description |
|---|---|
| `ip` | Node address |
| `role` | Role description (comment only, not used by logic) |
| `systemd` | Units managed by systemd on this node |
| `containers` | Containers expected on this node, used for health inventory |
| `procs` | Process signatures not managed by systemd (of the form `name\|match-string\|start-command`) |
| `health` | Health probe expression, of the form `name:http://...` or `name:exec:container command` |

`health` is the source of criteria for deployment acceptance and the portal health cards. When a component is added,
add a matching entry, otherwise the health inventory misses it.

## 2. Accounts and Secrets

### [langfuse]

| Key | Description |
|---|---|
| `origin` | Langfuse URL |
| `sso_email` | Initial administrator account |
| `sso_password` | Administrator password, placeholder must be replaced |

### [litellm]

| Key | Description |
|---|---|
| `ui_username` | Gateway admin console account |
| `ui_password` | Admin console password, placeholder must be replaced |

### [registry]

Private image registry credentials. No plaintext password may appear in the repository or in unit files; it is read
from this file at runtime.

| Key | Description |
|---|---|
| `REGISTRY_USER` | Image registry account |
| `REGISTRY_PASSWORD` | Image registry password |

### Secret Entries in [orchestrator]

| Key | Description |
|---|---|
| `openai_api_key` | Gateway call key (orchestrator side) |
| `internal_token` | Internal token for `/task` and `/task/stream`; if missing, 401 |
| `langfuse_public_key` / `langfuse_secret_key` | Observability reporting credentials |

## 3. Models and Inference

### [orchestrator]

| Key | Default | Description |
|---|---|---|
| `openai_api_base` | `http://localhost:4000/v1` | Points at the LiteLLM gateway; do **not** connect to a model backend directly |
| `model_name` | `agent-main` | Gateway alias. Switching the backend model changes only the gateway mapping; this stays as is |
| `pg_dsn` | `postgresql://agent:***@127.0.0.1:5432/agentdb` | Business database |
| `skill_pg_dsn` | Same as above (`host=...` form) | Skill database; same database as `pg_dsn`, different notation |
| `redis_url` | `redis://127.0.0.1:6379/0` | Session cache |
| `sandbox_url` | `http://127.0.0.1:8100/run` | Sandbox execution entry point |
| `langfuse_host` | `http://127.0.0.1:3000` | Observability service |
| `inference_mode` | `real` | `real` for real inference / `mock` for replay; switch through the portal (it runs a preceding health check) |
| `inference_mock_base` | `http://127.0.0.1:9301/v1` | Mock service address |

> **The fixed alias is a design constraint** `model_name` is always `agent-main`. Switching the backend model (local
> vLLM, llama-server, a commercial API) therefore requires only a gateway mapping change, with no edits to
> orchestrator code or prompts. The historical failure mode of "three endpoints out of sync" was fixed at the root by
> the alias mechanism.

## 4. Knowledge Base [knowledge]

| Key | Default | Description |
|---|---|---|
| `min_score` | `0.35` | Retrieval hit threshold (cosine similarity) |
| `kb_pg_dsn` | `postgresql://agent:***@127.0.0.1:5432/kbdb` | Vector store connection |
| `embed_url` | `http://127.0.0.1:8081` | Embedding service (llama-server hosting bge) |
| `doc_formats` | `md,txt,pdf,docx,pptx` | Formats accepted for ingestion |
| `chunk_size` | `500` | Target chunk length (characters) |
| `chunk_overlap` | `64` | Overlap between chunks |
| `topk` | `5` | Default number of results returned |

## 5. Sandbox [sandbox_pool]

| Key | Default | Description |
|---|---|---|
| `max_containers` | `8` | Container pool ceiling, related to the number of concurrent users |
| `idle_recycle_sec` | `900` | Idle recycle time |
| `cpu_cores` | `2` | CPU quota per container |
| `mem_gb` | `2` | Memory quota per container |
| `pids_limit` | `256` | Process count limit per container |

Heavy task tests (`heavy_tasks`) need an adequate CPU quota, otherwise the latency ceilings in the criteria are
brushed against.

## 6. Egress Control [egress]

Network egress policy for the sandbox.

| Key | Default | Description |
|---|---|---|
| `mode` | `open` | `open` allows egress without a proxy; `proxy` gives the sandbox network no default route, so only the egress proxy reaches the public network |
| `allow_file` | `/etc/agentstack/egress-allow.txt` | Domain allowlist, one suffix per line, subdomain matching supported |
| `proxy_port` | `3128` | Port the egress proxy listens on |

> **Upgrades and fresh installs have different defaults** An existing environment upgraded in place defaults to
> `open` (preserving the status quo and not silently breaking network-dependent tasks); a fresh installation is
> written as `proxy` by `prepare_components.sh`. The switch is an explicit action and never happens automatically.

## 7. Audit and Security

### [audit]

| Key | Default | Description |
|---|---|---|
| `spool_dir` | `/var/log/agentstack/audit` | Directory where audit logs are written |
| `retain_days` | `14` | Retention in days |
| `fsync` | `1` | Whether every record is synced on write |

### [security]

| Key | Default | Description |
|---|---|---|
| `ssh_policy` | `enforce` | Policy mode of the SSH operations MCP |
| `ssh_rule_packs` | `base,critical_paths,db` | Enabled rule packs |
| `ssh_allow_hosts` | empty | Allowlist of operations target hosts; empty means unrestricted |

With `ssh_policy=enforce`, dangerous commands (deleting critical paths, operating on the database directly, and so
on) are blocked and require explicit confirmation. See [Security Model](25-security.md).

## 8. Version Migration [migrate]

| Key | Default | Description |
|---|---|---|
| `dir` | `/opt/agentstack/migrations` | Schema version migration directory, shipped in the deployment payload under `release/migrations` |

## 9. Observability Port [tracing]

| Key | Default | Description |
|---|---|---|
| `LF_PORT` | `3000` | Langfuse front-end port, used by the portal to build observability links |

## 10. Changing Configuration Correctly

1. **Change the template, not only the live file**: a change intended to persist should also be made in
   `deploy/conf/agentstack.conf.example`, otherwise the next provisioning run overwrites it.
2. **Restart the affected service afterwards**: `systemctl restart agent-orchestrator` (orchestrator),
   `agent-portal` (portal), `agent-litellm` (gateway). Endpoint cards refresh about 15 seconds after the portal
   restarts.
3. **Change secrets through the provisioning script**: editing `internal_token` by hand leaves the portal and the
   orchestrator inconsistent, and every page returns 401. Re-provision, or update both places.
4. **Self-check after the change**: run `python3 -m engine.registry list` to confirm registrations agree, and check
   the portal "service health" view for all-green probes.

---

← [CLI Reference](21-cli.md) ｜ [Test Task and Criteria DSL](23-test-dsl.md) →
