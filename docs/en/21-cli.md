# CLI Reference

[简体中文](../zh/21-cli.md) ｜ **English**

The system provides six command-line entry points that run independently. They are plain Python scripts, invoked
from the repository root as `python3 <path>`, and do not depend on an additional CLI framework. This page is
organized by entry point and describes the subcommands, parameters and typical usage of each.

| Entry point | Path | Responsibility |
|---|---|---|
| Test executor | `tasks/taskrun.py` | List the task library, inspect a task, run tasks, produce reports |
| Knowledge base tool | `knowledge/kbctl.py` | Ingest, search and delete corpus documents, rebuild the index |
| Component registry | `engine/registry.py` | Register, heartbeat, resolve and deregister node components |
| Provisioning script | `prepare_components.sh` | Full all-in-one provisioning on a single node |
| Deployment wizard | `wizard.py`, `release/deploy_tools/wizard.py` | Graphical deployment / scaling / reset |
| Mock tools | `mock/recorder.py`, `mock/sanitize.py` | Record replay fixtures, check for sensitive residue |

## 1. tasks/taskrun.py

```bash
python3 tasks/taskrun.py <subcommand> [args]
```

| Subcommand | Effect |
|---|---|
| `list` | List the task library (filter with `--level` / `--type`) |
| `show <task_id>` | Print the full definition of one task (query, criteria, setup) |
| `run` | Execute tasks and score them; an HTML report is generated automatically by default |

`run` selects its target in one of three ways:

| Parameter | Meaning |
|---|---|
| `<task_id>` (positional) | Run this task only |
| `--task <id>` | Same as above, explicit form |
| `--suite <suite-name>` | Run one suite (by display name or suite id) |
| `--all` | Run the entire task library |

Execution parameters for `run`:

| Parameter | Default | Description |
|---|---|---|
| `--conc <N>` | 1 | Concurrency: number of tasks executing at the same time |
| `--vusers <N>` | 0 | Multi-user mode: submit through the full portal path as accounts `loadtest_1..N`; 0 disables it |
| `--no-report` | off | Skip automatic HTML report generation |

Typical usage:

```bash
# See which suites and tasks the task library contains
python3 tasks/taskrun.py list --level medium

# Definition and criteria of a single task
python3 tasks/taskrun.py show DP-01

# Run the loopback suite with 16 concurrent tasks
python3 tasks/taskrun.py run --suite loopback --conc 16

# Run all tasks spread over 2 users, no report
python3 tasks/taskrun.py run --all --vusers 2 --no-report
```

> **Concurrency and user count are not the same thing** `--conc` controls how many tasks are running at once;
> `--vusers` controls how many accounts the tasks are spread across. 16 tasks + `--vusers 2` = 8 tasks per user,
> taken in alternating order; `--conc 1 --vusers 2` = serial alternation rather than simultaneous execution.

## 2. knowledge/kbctl.py

```bash
python3 knowledge/kbctl.py <subcommand> [args]
```

| Subcommand | Parameters | Effect |
|---|---|---|
| `ingest <path...>` | `-r` / `--recursive` to recurse into directories | Ingest documents into the vector store |
| `list` | `--json` | List ingested documents |
| `delete <source_path>` | — | Delete by source path |
| `rebuild` | — | Rebuild the vector index |
| `search <query>` | `-k <N>` result count, `--json` | Search and print the matching chunks |

```bash
python3 knowledge/kbctl.py ingest ./corpus -r
python3 knowledge/kbctl.py search "expense reimbursement process" -k 5
python3 knowledge/kbctl.py list --json
```

> **The knowledge base is an optional component** Its contract is marked `optional: true`; when it is not enabled,
> retrieval tasks degrade automatically to the lightweight skill form. See [Knowledge Base](07-knowledge.md) for how
> to enable it.

## 3. engine/registry.py

The component registry records which component is installed on which node, on which port, and whether it is healthy.

| Subcommand | Effect |
|---|---|
| `init` | Initialize the registry schema |
| `register` | Register a component instance |
| `heartbeat` | Refresh an instance heartbeat |
| `deregister` | Deregister an instance |
| `resolve <component-name>` | Resolve the reachable address of a component |
| `list` | List all registered entries |

```bash
# Is this machine registered in the registry
python3 -m engine.registry list
# Which address a given component currently resolves to
python3 -m engine.registry resolve orchestrator
```

## 4. Single-node provisioning: prepare_components.sh

```bash
sudo bash prepare_components.sh
```

Runs in stages and can be invoked repeatedly (idempotent): dependency check → venv and pinned dependency versions →
PostgreSQL (pgvector) database creation and schema load → configuration rendering → systemd installation → service
start. Each step decides whether it has already been applied by looking at **content / directory**, and a second run
prints "satisfied, skipping".

The installation generates the gateway master key, the LiteLLM UI password and `internal_token` at random and prints
them to the terminal; record them immediately.

## 5. Deployment wizard

| Entry point | Purpose |
|---|---|
| `python3 wizard.py` | Graphical wizard for single-node provisioning, reachable at `:8300` in a browser |
| `python3 release/deploy_tools/wizard.py` | Multi-node deployment / runtime scaling / two-level reset |

```bash
# Start the wizard (foreground)
python3 wizard.py

# Or start it from the distributed release directory
cd release/deploy_tools && bash start.sh
# Open: http://<this-host-IP>:8300/
# Stop: pkill -f deploy_tools/wizard.py
```

The wizard is designed to **run and stop**: the installation needs the freedom to stop and start services freely (an
L2 full reset even destroys the portal itself), so no persistent service is installed. If a persistent instance is
genuinely required, create a separate enabled unit and make the wizard support idempotent restarts.

## 6. Mock Tools

### 6.1 Recording: mock/recorder.py

Starts an OpenAI-compatible proxy that records the requests and responses of real inference as replay fixtures.

| Parameter | Description |
|---|---|
| `--upstream <url>` | Upstream inference endpoint (`.../v1`) |
| `--port <N>` | Port the recording proxy listens on |
| `--outdir <dir>` | Fixture output directory |
| `--label <name>` | Fixture label, included in the file name |

```bash
python3 -m mock.recorder --upstream http://<model-host>:8001/v1 \
  --port 9399 --outdir ./mock/fixtures --label demo
```

Before recording, point the orchestrator's model endpoint temporarily at the recording proxy. Passwords and internal
addresses in the recorded artifacts are redacted automatically, and the mapping is written to `mock/mapping.json`.

### 6.2 Residue check: mock/sanitize.py

```bash
# Check a single file or a whole directory (read-only, no modifications)
python3 -m mock.sanitize --check mock/fixtures
```

The exit code is 1 when plaintext password residue is found, so the command can be used directly as a gate in the
recording pipeline. `--limit <N>` controls how many entries are printed per category.

## 7. Exit Code Conventions

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | Business failure (criteria not met, residue found, invalid arguments) |
| 2 | Argument parsing error |

---

← [HTTP API Reference](20-api.md) ｜ [Configuration Reference](22-configuration.md) →
