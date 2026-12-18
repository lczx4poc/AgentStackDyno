# Multi-user and Isolation

[简体中文](../zh/12-multiuser.md) ｜ **English**


> v3.7 moves the system from a single-user demo state to a multi-user isolated state: every user has a separate login identity, sandbox container, file subtree, and private knowledge base domain. All five layers are partitioned per user, and the isolation capability ships with 8 verification criteria that run in seconds.

Identity injection **enforced by the server** · Sandbox **a dedicated container per user** · Isolation criteria **8 automatable checks**

## 1. Capability Overview

Multi-user support is built from five cooperating layers, and any single layer can block an unauthorized access on its own:

| Layer | What it isolates | Mechanism |
|---|---|---|
| **Identity layer** | Who is using the system | Login gate plus server-side identity injection (client-supplied identities are discarded) |
| **Session layer** | Conversation history | Redis keys partitioned as `mt:sess:{uid}:{sid}` |
| **Sandbox layer** | Code execution | A dedicated pool container per user (physical isolation) plus a hardened baseline |
| **File layer** | Workspace and artifacts | The workspace is partitioned into `u_{user}` subtrees, and a container mounts only its owner's subtree |
| **Data layer** | Knowledge base / database | KB documents live in per-owner domains; agent_ro has privileges revoked on sensitive tables |

## 2. User Model and Login

### 01. Account System

- **Account storage**: the `users` table of the `agentdb` database; passwords are hashed with PBKDF2-SHA256 (200,000 rounds) and no plaintext is stored.
- **First-boot bootstrap**: the first start of a fresh deployment creates `admin` (administrator) and `taskrun` (the test execution identity). The initial admin password is written to the server-side `logs/admin_bootstrap.txt` (readable by root only); change it in User Management after logging in.
- **Sessions**: a successful login issues an HttpOnly cookie; the server stores a hash of the token (cached in-process for 120 seconds to speed up validation).

### 02. Login Gate

- Any browser request to any page without a login is answered with a 302 redirect to `/login`.
- Unauthenticated programmatic API calls return 401.
- The allowlist admits only paths with no sensitive surface, such as the login page, the version probe, and health checks.

### 03. User Management

The User Management card on the settings page (`/settings`) supports creating accounts, resetting passwords, and deleting accounts (admin only). The `loadtest_N` accounts used by the test executor can be created and reset in bulk by an admin.

## 3. Server-side Identity Injection

This is the security foundation of the whole multi-user system: **user identity comes only from the server-side session, never from the request body**.

- Browser → portal: after validating the session, the portal **forcibly rewrites** the current user identity into the request it forwards to the orchestrator; any `user_id` supplied in the request body is discarded.
- Portal → orchestrator, and test executor → orchestrator: the internal channel carries an `X-Internal-Token`; a missing or mismatched token returns 401 immediately.
- Effect: a user who logs in as userb and forges `user_id: admin` when submitting a task still lands in the `userb-*` session domain — the forgery has no effect.

## 4. Sandbox Container Pool

- **Dedicated container**: the first time a user executes code, the sandbox node creates a `sandbox-u{user}` container on demand; the `/workspace` inside the container mounts only that user's file subtree.
- **Hardened baseline**: containers drop all Linux capabilities (CapDrop ALL), forbid privilege escalation (no-new-privileges), cap CPU and memory (2 cores / 2G), and limit the process count (pids 256).
- **Pool management**: each node holds at most 8 pool containers, and an idle container is reclaimed after 15 minutes (containers are stateless and all files live in the host subtree, so reclaiming loses nothing).
- **Multiple sandbox nodes**: see Section 6; the orchestrator can distribute requests round-robin across several sandbox nodes.

## 5. Isolation Matrix

Isolation as observed when user A and user B use the system at the same time:

| Operation | What A sees | What B sees |
|---|---|---|
| A writes `note.txt` in the sandbox | Its own content | Not visible (container and subtree, double isolation) |
| Artifacts produced by A's task | The artifact panel lists only A's own | Not visible |
| A uploads a private knowledge document | Search hits it | A search with the same term does not hit |
| A's multi-turn conversation history | Complete and continuous | Not visible |
| Querying sensitive database tables (model endpoints / SSH credentials / users table) | permission denied | permission denied |

## 6. Multi-Sandbox Horizontal Scale-out (v3.7)

The sandbox is the horizontal scaling axis of the system. Since v3.7 the orchestrator supports **multiple sandbox nodes**:

- **Configuration**: the `sandbox_url` configuration key accepts several sandbox node addresses separated by commas, so two nodes can be registered at the same time.
- **Placement**: the orchestrator distributes requests round-robin across the nodes. Each node's bridge is stateless and the workspace is shared over NFS, so switching between nodes is completely transparent to tasks and users.
- **Adding a node**: since v3.8 the Deployment and Operations → Cluster Scaling page (`/cluster-scale`) turns scaling into one-click pipelines — an idempotent eight-step scale out (materials / NFS / images / components / automatic observability onboarding / registration / acceptance) and a scale in with four guardrails. When it finishes, the portal restarts automatically to refresh the node display. This has been demonstrated on an A/B dual-cluster setup: sandbox node scale in → redeploy → scale out, a closed loop along the whole chain (see [Chapter 9](09-ops.md)).
- **Link to multi-user test runs**: the user count selector in the Test Center executes the full login chain with loadtest_1..N accounts; the report is accompanied by a "multi-user execution view", and the observability and analysis page has a live sandbox container to user card (see [Chapter 5](05-testcenter.md)).
- **Capacity impact**: sandbox code execution is decoupled from the orchestrator and inference, so sandbox nodes can be scaled by adding machines independently, which directly dilutes the execution queue under multi-user concurrency.

## 7. Isolation Verification (crossuser_check)

Isolation is not a verbal promise — the system ships with 8 deterministic criteria that complete in seconds and return an exit code that can be wired into CI:

| # | Criterion | What it proves |
|---|---|---|
| C1 | Sandboxes do not write across each other | Two users write a file of the same name and each reads back its own |
| C2 | Host subtrees are mutually exclusive | Files physically land in the respective host subtrees |
| C3 | Mutual invisibility inside containers | **Direct proof of physical isolation** (ls inside a container shows only that user's files) |
| C4 | Artifact domain filtering | The artifact API filters by logged-in user |
| C5 | Private KB domain | The owner gets a hit; others do not |
| C6 | Session domain partition | Redis session keys do not cross |
| C7 | Sensitive tables have privileges revoked | permission denied at the database layer |
| C8 | Concurrency race | 8 users writing a file of the same name concurrently: 8/8 correct |

How to run: execute `tasks/crossuser_check.py` on the deployment machine (`--users N` adjusts the concurrent user count; in a multi-sandbox environment an environment variable specifies the sandbox address).

## 8. Security Boundary Statement

Layered against Muse (a VM isolation approach for public multi-tenant agents), this section states the exact boundary of the isolation strength of this system:

> **Note** **Isolation model positioning**: this system uses a three-layer model of "dedicated container per user + hardened baseline + partitioned data plane", whereas Muse uses "dedicated VM (virtual machine) per user + jail inside the VM + network egress approval". The two target different threat scenarios: Muse targets mutually untrusted tenants on the public internet, while this system targets **trusted intranet deployments** (enterprise testing, demos, and POCs).

### 01. What This System Does

- **Physical isolation between users**: code from different users runs in different containers, and their file systems are mutually invisible (proven directly by C3).
- **Reduced attack surface**: containers drop all Linux capabilities, forbid privilege escalation, and apply three limits on CPU, memory, and process count — a process inside the container cannot escalate its privileges or exhaust host resources.
- **Partitioned data plane**: files, artifacts, knowledge base, sessions, and the database are all partitioned per user, and this does not depend on the application layer policing itself (privileges are revoked directly at the database layer).
- **Unforgeable identity**: identity injection happens on the server, and the internal channel validates a token.

### 02. What This System Does Not Claim

- **Kernel-level escape protection**: containers share the Linux kernel with the host, so if malicious kernel exploit code is executed, container isolation is weaker than VM isolation. This is the inherent boundary of container isolation and is not offset by the hardened baseline.
- **Network egress control**: a container can reach the deployment intranet (the sandbox network and the business network are on the same segment). Muse-style egress allowlist approval is not implemented.
- **Adversarial malicious tenants**: the users of this system are isolated under the assumption of trusted members of an organization; this is not an adversarial scenario between mutually untrusted tenants.

### 03. Upgrade Path

The sandbox execution layer is already abstracted behind a unified interface (the bridge): containers, microVMs (Firecracker and similar), and virtual machines are all selectable backends. If a deployment scenario moves to public multi-tenant use, the execution backend can be switched to microVM/VM without changing the orchestrator or the toolchain, reaching isolation strength on par with Muse; network egress approval is layered on as a separate component.

> **Caution** **The boundary in one sentence**: for intranet POC and testing scenarios, the multi-user isolation of this system achieves mutual invisibility between users, bounded resources, and a sealed data plane; to expose the system to mutually untrusted external users, the execution layer must first be upgraded (a microVM/VM backend) and network egress control added.

---

← [FAQ](11-faq.md) ｜ [Cluster Scaling](13-scale.md) →
