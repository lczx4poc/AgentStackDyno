# System Settings

[简体中文](../zh/10-settings.md) ｜ **English**


> System settings are split by function into three separate pages, reachable from second-level sidebar entries since v3.8: `/settings` (model access, portal service maintenance, host credentials, and inference mode, in four stacked cards), `/skills` (skill management), and `/users` (user management, admin). The goal is to complete the entire configuration flow in the browser UI with zero SSH.

**4 cards + 2 pages** · Model switching **takes effect live** · Inference mode **requires second confirmation**

## 1. Page Overview

System settings consist of four configuration cards and two separate pages, each saved and validated independently:

| Card / page | Location | Content | How it takes effect |
|---|---|---|---|
| **Model Access** | `/settings` | Register / edit / delete backend model endpoints; select the default model | Applied live by LiteLLM on save (no restart) |
| **Portal Service Maintenance** (new in v3.8) | `/settings` | One-click restart of the portal web service (admin) | Restarts in the background after a second confirmation; the page recovers automatically in about 10 seconds |
| **Host Credentials** | `/settings` | Host account registration for remote SSH operations | Takes effect immediately on save |
| **Inference Mode** | `/settings` | Switch between real inference and mock inference (new in v3.6) | Switching restarts the gateway for about 40–60 seconds |
| **Skill Management** (separate page) | `/skills` | Create, read, update, and delete entries in the L4 skill layer | Takes effect immediately on save |
| **User Management** (separate page, admin) | `/users` | User account and role management (new in v3.7) | Takes effect immediately on save |

> **Why restart the portal** The node list and architecture topology on the overview page are injected from cluster.json **when the portal starts** — after scaling the cluster or changing the topology, this button provides a one-click restart to refresh the display (since v3.8 the scaling pipeline also restarts the portal automatically; this button remains as a manual fallback).

## 2. Model Access

The Model Access card answers which model actually sits behind the orchestrator:

- **Endpoint registration**: register the model name, `api_base`, and `api_key` of a backend model, with multiple endpoints coexisting, editable, and removable.
- **Default model**: designates the endpoint the orchestrator actually uses. The orchestrator only knows the `agent-main` alias — switching the default model repoints the alias, with **zero changes on the orchestrator side**.
- **Connectivity self-check**: `/v1/models` is probed before saving, and an unreachable endpoint is rejected outright, so a broken endpoint cannot be saved.
- **Live application**: on save the LiteLLM gateway updates its routing dynamically; no service restart is required.
- **Linked status**: the "LLM Inference" health card on the overview page follows the default endpoint — it refreshes automatically within about 15 seconds of a switch, with no restart.

> **The standard endpoint switch** Three steps in the browser — register → self-check → set as default — complete a real endpoint switch end to end. Past pitfalls such as endpoints falling out of sync in three places have been fixed at the root by the alias mechanism.

## 3. Inference Mode (New in v3.6)

The Inference Mode card controls whether conversation traffic goes to **real inference** or to the **mock inference service (mock)**. The normal mode is always real inference; mock is a special mode in which conversation traffic is served by replaying fixture scripts, **intended for loopback tests only**, and off by default.

### 3.1 Switching Rules and Protections

| Protection | Description |
|---|---|
| **Second confirmation** | Switching is a heavy operation: it runs only after explicit confirmation in a dialog, which prevents a stray click from producing invalid test conclusions |
| **Switch window** | Switching restarts the gateway for about 40–60 seconds, during which conversations are unavailable; the page polls the progress log |
| **Mock preflight** | Before switching to mock, the system checks that the mock service is healthy and that the fixture count is greater than 0; otherwise the switch is refused |
| **Real-inference fallback** | Switching back to real inference re-renders the gateway configuration with the PostgreSQL `model_endpoints` table as the single source of truth; if the table is empty (a brand-new environment), endpoints are restored automatically from the `.bak_inf` backup taken before the switch |
| **Cross-checked status** | The state shown in the card is derived by cross-checking the conf against the gateway yaml, which prevents a single source from drifting into a display that disagrees with reality |

### 3.2 Where the Mock Service Is Deployed

The mock inference service is a **standard feature**, shipped with the release as the `mock` component and bound to the **observability node** (the observability node is not a primary business component, so its own performance needs no attention). In an all-in-one single-machine deployment the observability node shares the machine with the business roles and traffic goes over the local channel. Switching is done entirely from the System Settings page; there is no need to log in to the node that hosts the mock service.

> **Mock reports must be isolated from official baselines** In mock mode the pass rate is always 100%, so reports carry an `inference_mode=mock` field and a separate title for physical isolation. **Mock reports must never be mixed into official baseline figures**; for what loopback tests are for and how to use them, see [Chapter 5](05-testcenter.md) · Loopback Test.

## 4. Skill Management and User Management

- **Skill Management** (separate `/skills` page): maintains entries in the L4 skill layer (trigger conditions, injected content). Skills are retrieved and injected by query semantics during orchestration; changes take effect immediately, with no restart.
- **User Management** (separate `/users` page, admin): user account creation, role assignment, and password management — the account entry point of the multi-user isolation system (see [Chapter 12](12-multiuser.md)).

## 5. Cautions

| Item | Description |
|---|---|
| Where configuration is stored | All configuration is written to the server-side `conf` (line-level writes, so manual comments survive); an L1 reset clears business data while component configuration is kept |
| Do not edit the gateway yaml by hand | The gateway configuration for real inference is rendered from the `model_endpoints` table, so manual edits are overwritten on the next switch |
| Conversations misbehave after switching to mock | Mock only replays recorded fixture scripts, so unrecorded conversations miss (an explicit error rather than a fabricated answer) — this is by design, and switching back to real inference resolves it |
| Version consistency | The System Settings page ships with the portal; if the portal and engine versions drift apart, align them first as described in [Chapter 9](09-ops.md) · Version Upgrades |

---

← [Operations](09-ops.md) ｜ [FAQ](11-faq.md) →
