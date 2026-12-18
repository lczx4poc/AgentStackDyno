# Deployment Guide

[简体中文](../zh/03-deploy.md) ｜ **English**


> The complete path from a bare system to 15 fully provisioned components. The primary path is the five-step deployment wizard.

Primary path **Web wizard :8300** · alternative **deployctl CLI** · deployment payload **assembled on demand**

> **Two deployment paths — pick the right entry point first** This page describes deployment from the **offline deployment payload** (containing image snapshots and wheels, with zero external network dependency). Starting from this repository's source code, those offline assets are not present; use the **online provisioning** path instead: `python3 wizard.py` (Web wizard, :8300) or `sudo bash prepare_components.sh` (command line). Both call the same component provisioning logic; only the dependency source differs — pulled online versus bundled offline.

## 1. Before Deployment

| Item | Requirement |
|---|---|
| Nodes | At least 1 (all-in-one), 4 recommended (four separated roles); all reachable as root and mutually reachable on the intranet |
| Operating system | Linux, time zone uniformly Asia/Shanghai, intranet time sync between nodes |
| Release package | `AgentStackDyno_YYYYMMDD_vX.Y.tar.gz`, offline and self-contained |
| Network | Zero external dependency: images, wheels, and code are all embedded in the package |
| Credentials | Root credentials for each node; ed25519 mutual trust recommended across the cluster |

## 2. Release Package Layout

The deployment payload is the product of the "offline self-contained" hard principle: extract and use, with no dependence on any public resource.

| Content | Description |
|---|---|
| `images-registry.tgz` | Private registry storage snapshot (about 1.7 G); extraction loads it into the registry |
| `wheels/` | Python dependency wheels for each component (uniformly python3.11), for offline installation |
| `code/` | Component code packages (orchestrator / portal / knowledge / engine, etc.) |
| `contracts/` | Component contract YAML (authoritative directory `/opt/agentstack/contracts`) |
| `release/` | The wizard itself (the `:8300` service) and the `VERSION` file |

> **No runtime state in the deployment payload** Runtime directories such as `portal/ deploy_jobs/ wizard_state/ wizard_logs/ reports/` must not be mixed into the package — these are site state and should not be distributed with it.

## 3. Five-Step Deployment Wizard (Primary Path)

The wizard is a standalone service (default `:8300`) started by `agent-bootstrap`. It is both the deployment entry point and the environment reset entry point — because an L2 reset destroys the Portal itself, the wizard must be independent of the objects it manages.

① Environment check → ② Add nodes → ③ Generate configuration → ④ Run deployment → ⑤ Deployment self-check

| Step | Action | Key points |
|---|---|---|
| ① Environment check | The wizard identifies fresh / deployed / partial | fresh allows a full deployment; deployed collapses the wizard; partial allows only a full reset |
| ② Add nodes | Add one node record per role (name + IP + role bundle) | The four role bundles do not overlap; all-in-one needs four records with distinct names |
| ③ Generate configuration | Generate cluster configuration from the inventory and write it to `agentstack.conf` | This step creates the partial intermediate state (generated but not installed) |
| ④ Run deployment | The engine installs the 13 components by contract, showing per-component status | Each step runs check → run → verify, idempotent and resumable |
| ⑤ Deployment self-check | Health checks and version string validation | The version string must match the package name exactly; any mismatch marks the site as stale |

### Starting the Wizard Manually and Autostart After Reboot

The deployment wizard is **not a resident service** but a process started on demand during deployment. Its systemd unit is `agent-bootstrap`, of type **static (cannot be `enable`d)** — therefore **the wizard does not start automatically after a reboot** and must be started by hand. The other resident units (`agent-orchestrator` / `agent-portal` / `agent-litellm` / `agent-embedding`) are all `enabled` and recover automatically after a reboot, so the symptom is "every service looks fine, but the deployment wizard is unreachable".

After a reboot, start the wizard with:

```
cd /opt/agentstack/release/deploy_tools && bash start.sh

# Open: http://<this-host-IP>:8300/
# Stop: pkill -f deploy_tools/wizard.py
```

> **The code location is easy to get wrong** The wizard code is at `release/deploy_tools/wizard.py`, **not** `/opt/agentstack/deploy_wizard/` (the latter is an empty directory).

> **Historical issue (fixed)** In older versions, running `start.sh` a second time failed with `Failed to start transient service unit: Unit agent-bootstrap.service already exists.` The root cause was that after a transient unit created by `systemd-run --collect` stopped, `/etc/systemd/system/agent-bootstrap.service` remained as a static unit, so the next `systemd-run` collided with the same name — in other words, **the script could only ever succeed once and was guaranteed to fail after a reboot**. The current version fixes this in two places: it runs `systemctl stop` + `reset-failed` before starting to clear the leftover unit, and it **falls back to a direct nohup start** when `systemd-run` fails (the old version fell back only when `systemd-run` was absent). A message saying "systemd-run failed, falling back to direct nohup start" is a normal fallback and the wizard still comes up.

> **Should it autostart at boot** The wizard must be free to stop and start during installation (an L2 full reset destroys the Portal itself, for example), so "stop when done" is intentional. If a resident autostart is genuinely required, create a separate enabled unit and make the wizard tolerate repeated idempotent starts, rather than changing the transient semantics of the existing `agent-bootstrap`.

## 4. All-in-One Deployment Notes

Fill the IP of all four roles with the same machine and the result is a single-machine deployment. Besides the two hard rules ("distinct node names + all four roles present"), four adaptation points need attention (all fixed in earlier releases):

| # | Adaptation point | Handling |
|---|---|---|
| 1 | NFS self-mount loop | The client skips when `ip == server_ip`, preventing the server from mounting itself |
| 2 | Prometheus targets | Generated dynamically from the inventory instead of hard-coding cluster IPs |
| 3 | sandbox subnet conflict | Falls back to Docker automatic allocation when creating the fixed subnet fails |
| 4 | Langfuse port collision | langfuse-web moved to 13000 and langfuse-redis to 16379, with URLs updated accordingly |

> **On false partial reports** If the wizard home page shows a "deployment residue detected" banner in the legitimate intermediate state of "generated but not installed", this is a presentation-layer block. There are two ways out: run a full reset in the UI and fill in the form again, or drive the deployment flow directly through the API (the `/api/install` endpoint itself does not validate tier state).

## 5. Command-Line Deployment (Alternative Path)

The engine also offers a CLI path, suitable for automation and batch scenarios:

```
# 1. Extract the package and enter its directory
tar xzf AgentStackDyno_YYYYMMDD_vX.Y.tar.gz && cd AgentStackDyno_*

# 2. Import images into the local registry (extraction loads them)
# 3. Plan and install from the inventory
python3 deployctl plan
DEPLOY_YES=1 python3 deployctl install

# 4. Install a single component only (idempotent and resumable)
DEPLOY_YES=1 python3 deployctl install --only knowledge

# 5. Check status / uninstall
python3 deployctl status
python3 deployctl destroy
```

## 6. Post-Deployment Acceptance

| Acceptance item | Standard |
|---|---|
| Component installation | 13 of 15 components PASS, zero FAIL |
| Idempotency | A second install prints "already satisfied, skipping" for every step |
| Version consistency | `release/VERSION` matches the version string the Portal publishes |
| End-to-end conversation | Send one task; the orchestrator answers normally and writes a report |
| Spot check | Spot-check cases match the existing baseline, with no regression |

> **Four layers of version validation** The `VERSION` file → `start.sh` blocking → wizard preflight characteristic block → frontend red banner. Together the four layers prevent "deploying a stale package by mistake".

> **Upgrade reminder** After changing `VERSION`, **restart both `agent-bootstrap` and `agent-portal`** — the version string is a constant read at process start and does not take effect without a restart.

---

← [Architecture and Component Contracts](02-architecture.md) ｜ [Portal Overview](04-portal.md) →
