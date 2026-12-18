# Operations

[简体中文](../zh/09-ops.md) ｜ **English**


> Environment reset is the undo button for this system: no matter how badly an environment is broken, it can be returned to a clean state and started over.

## 1. Deployment and Operations Page (`/ops`) and Cluster Scaling (`/cluster-scale`)

The Deployment and Operations page of the portal provides two blocks: the environment state card and an outbound entry card for the deployment wizard. The **Cluster Scaling** sub-page in the same sidebar group (new in v3.8) carries runtime scale out and scale in of sandbox nodes.

### 1.1 Cluster Scaling (New in v3.8)

The Cluster Scaling page turns runtime scale out and scale in of sandbox nodes into one-click pipelines:

- **Scale out**: entering the IP of a new node triggers an eight-step idempotent pipeline — preflight checks → material distribution → NFS data plane mount → image onboarding (including automatic seeding of missing sandbox images from the central registry) → sandbox component install → observability onboarding (node-exporter and cAdvisor installed and registered as Prometheus targets) → cluster registration → end-to-end acceptance.
- **Scale in**: removal runs only after four guardrails (a lower bound on sandbox endpoints, a pool container check, component uninstall, and cleanup of registrations and the data plane) have all passed.
- **Immediate display**: the node list and topology on the overview page are injected when the portal starts — once a scaling pipeline finishes it **restarts the portal automatically**, so no manual refresh is needed.

### 1.2 Why the Wizard Is a Separate Service

The deployment wizard runs on its own port (`:8300`) and is not part of the portal. This is an architectural decision: **the manager and the managed must be separate**:

- The wizard is responsible for bringing an environment from a bare system to 13/13, and also for **destroying it back to a bare system**.
- The portal is itself one of the managed objects — an L2 full reset destroys the portal along with everything else.
- If the wizard were embedded through an iframe, the parent page would die first during an L2 reset; during a fresh deployment the portal does not exist yet, so there is nothing to embed into.

> **Zero-coupling design** The outbound entry card keeps the wizard and the portal at zero coupling: reset and deployment never affect each other. The card also shows the wizard health-check endpoint and version number, which makes version drift between the two services easy to spot.

## 2. Distinguishing the Three Environment States

The wizard detects the current environment state automatically, and the portal shows a matching badge at the top of the page:

| State | Determination | Permitted operations |
|---|---|---|
| fresh | 0 ledger entries + conf does not exist + 0 containers | Fresh deployment wizard |
| deployed | Deployment ledger complete (install has succeeded) | Daily use; reinstalling requires a reset first |
| partial | 0 ledger entries + conf exists (generated but not installed) and similar intermediate states | Only a full reset is allowed |

## 3. Two Reset Tiers

The system offers two reset granularities, covering both "clear the data only" and "return the machine to bare metal".

### 3.1 L1 Lightweight Reset (Minutes)

Keeps components and images and clears only business data. Suited to clearing the field before re-running tests:

- Clears all business data: tasks, conversations, reports, knowledge base corpus, and Langfuse observability data.
- Recreates the NFS workspace and rebuilds the databases as empty databases.
- Keeps components, images, configuration, and the release exactly as they are.
- On completion, seed data (skill table, task library, and so on) is **re-seeded** automatically.

### 3.2 L2 Full Reset (Destroy Back to a Bare System)

Takes the machine all the way back to bare metal. Suited to verifying the full fresh-deployment loop:

- Destroys all components and cleans up physically: containers, images, data volumes, configuration.
- Removes `/opt` and the python3.11 environment; keeps chrony, the time zone, SSH trust, and the release itself.
- **Backs up** the ledger and configuration to `/root/release_backup_<timestamp>` before running.
- On completion the wizard returns to the fresh state.

> **L2 is a destructive operation** It requires a second confirmation and the cluster name typed in. Afterwards the portal is gone as well — which is exactly why the wizard must be independent of the portal.

## 4. Self-checks After a Reset

Before redeploying after an L2 wipe back to bare metal, note two historical pitfalls:

| Pitfall | Symptom | Handling |
|---|---|---|
| Wizard transient unit points at deleted files | After python3.11 is removed the wizard fails with 203/EXEC | Run `start.sh` again to start the wizard |
| Knowledge base empty after a fresh deployment | The release ships the corpus but does not ingest it, so KR-family tasks lose points | Step 7 of the knowledge component, `kb-fixtures`, ingests it automatically (idempotent) |

## 5. Version Upgrades

1. Copy the new deployment payload to the target node and compare the md5 and version string.
2. Before upgrading, running an L1 reset to clear business data is recommended (so old data does not skew the verdict).
3. Run the deployment wizard or `deployctl install`.
4. **After an upgrade, `agent-bootstrap` and `agent-portal` must be restarted** — the version string is a constant fixed at process startup.
5. Verify that `/api/version` matches the package name.

> **Idempotence is the basis of upgrades** Every install step in the engine decides whether it has already been applied based on **content and directories**. An upgrade can therefore update only what changed, and a second install reporting "already satisfied, skipping" is proof of genuine idempotence.

## 6. System Settings

System settings are split into separate pages by function (second-level sidebar entries: **Model Access** `/settings`, **Skill Management** `/skills`, **User Management** `/users`). See [Chapter 10](10-settings.md) · System Settings. Switching the inference mode restarts the gateway (about 40–60 seconds) and is therefore a heavy operation, treated on the same level as the version upgrades and environment resets in this chapter — confirm that no test run or conversation is in progress before switching.

## 7. MCP Services (Operating Them After the v4.3 Service Split)

Since v4.3 the five MCP servers no longer hang under the orchestrator process tree; each is its own systemd service. At startup the orchestrator resolves them through the registry by **tool capability**, and if one server goes offline at runtime only its own tools are affected — it does not take the other four down with it.

| Service | Unit / port | Tool count | Upstream |
|---|---|---|---|
| kb | `agent-kb-mcp` · 9303 | 1 | Local embedding + vector search |
| fs | `agent-mcp-fs` · 9304 | 14 | mcp-server-filesystem (node20) |
| pg | `agent-mcp-pg` · 9305 | 1 | mcp-server-postgres (**read-only** DSN) |
| fetch | `agent-mcp-fetch` · 9306 | 1 | mcp-server-fetch (litellm venv) |
| ssh | `agent-mcp-ssh` · 9307 | 15 | mcp-ssh 0.2.7 (standalone venv) |

### 7.1 Three Self-check Commands

```
systemctl status agent-mcp-fs --no-pager                  # is the unit running
curl -s http://127.0.0.1:9304/health                      # are the bridge and its upstream ready
cd /opt/agentstack && python3 -m engine.registry list      # is this machine registered in the registry
```

> **Criterion: ppid must be 1** Take the PID from `systemctl show agent-mcp-fs -p MainPID --value` and look at its parent process. A parent of 1 is what proves the server is genuinely service-based; if the parent is the orchestrator, the server is still inside the process tree (most likely `mcp_config.json` was written back in the `command` form).

### 7.2 What Happens When One Is Stopped

| Operation | Symptom | Blast radius |
|---|---|---|
| Stop the service, then restart the orchestrator | The log shows `[mcp] <name> attach failed (isolated)` and the other servers mount normally | Only that server's tools are unavailable |
| Stop the service while running | The model receives a readable error text and the session does not crash | That tool call fails; everything else continues as usual |
| Registry heartbeat times out | After the 45-second TTL the entry turns `down` and the orchestrator connects directly through `fallback.url` | If the process is still alive, the direct connection restores service |

Recovery is always `systemctl restart agent-mcp-<name>`; the bridge reconnects to its upstream and re-registers automatically, without restarting the orchestrator.

### 7.3 Reverting to the stdio Form (Available for One Release Cycle)

The orchestrator supports three connection forms: `service`, `url`, and `command`. To fall back temporarily to process-tree mode, change the relevant server in `orchestrator/app/mcp_config.json` back to `{"command": "...", "args": [...]}` and restart the orchestrator; the v4.3 upgrade left a backup of the original stdio configuration, which can be restored directly for comparison.

> **Where the credentials live** The read-only pg DSN exists only in `/etc/agentstack/mcp-services.env` (`0600`) and is injected by systemd through `EnvironmentFile`; neither the repository nor the unit files ever contain a password. After rotating the password, run `systemctl restart agent-mcp-pg`.

---

← [Observability](08-observability.md) ｜ [System Settings](10-settings.md) →
