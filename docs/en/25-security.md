# Security Model

[简体中文](../zh/25-security.md) ｜ **English**

This page describes the trust boundaries, credential handling and known limitations of the system. The goal is to
let deployers know precisely **which risks are covered and which must be borne by the surrounding environment**,
rather than to offer a blanket conclusion that "the system is secure overall".

## 1. Trust Boundaries

The system consists of five mutually isolated execution domains; anything crossing a domain boundary is treated as
untrusted input.

| Domain | Hosts | Trust level | Access method |
|---|---|---|---|
| Browser | Portal pages | Untrusted | Session cookie + CAPTCHA login |
| Portal | Management API, page rendering | Trusted (server side) | Listens on the internal network only |
| Orchestrator | Agent graph execution, tool dispatch | Trusted (server side) | `X-Internal-Token` validation |
| Sandbox | User code execution | **Untrusted** | Container isolation + resource limits + egress control |
| Data layer | PostgreSQL, Redis, vector store | Trusted | Read-only accounts + least privilege |

The key design decision: **the sandbox is the only place where untrusted code executes**. Model-generated code runs
only here, the container carries CPU / memory / process count limits, the working directory is fixed at
`/workspace`, and it does not share write access with the host file system.

## 2. Credential Management

### 2.1 The Three Credential Classes and Their Locations

| Credential | Location | Permissions | Generation |
|---|---|---|---|
| Orchestrator internal token | `/etc/agentstack/agentstack.conf` `[orchestrator]` | 0600 | Randomly generated at provisioning time |
| Database passwords (read-write / read-only) | Same file, section per component | 0600 | Randomly generated at provisioning time |
| Image registry credentials | Same file, `[registry]` | 0600 | Randomly generated at provisioning time |

`prepare_components.sh` generates these passwords on site during installation and prints them to the terminal.
**Multi-node deployments must fill in the configuration file themselves**, and each node should have independent
passwords — do not spread one set of passwords across the whole fleet.

### 2.2 What Must Never Appear in the Repository

| Category | Constraint |
|---|---|
| Real passwords | Not allowed in source, configuration templates, unit tests or comments. Use synthetic values such as `P@ss!2026` in examples |
| Real internal addresses | Documentation and templates use `192.0.2.x` (the RFC 5737 documentation range) or the `<orchestrator-host>` placeholder |
| Secret files | Do not commit `.env`, `secrets.json` or private keys |
| Runtime state | `portal/`, `deploy_jobs/`, `wizard_state/`, `reports/` do not enter version control |

### 2.3 Rotation

| Object | Rotation method | Impact |
|---|---|---|
| Orchestrator internal token | Restart both the orchestrator and the portal after editing configuration | Every `/task` call returns 401 in the interim |
| Database password | Change the database and the configuration, restart the affected services | Brief connection failures |
| Gateway key | Change it in "System Settings → Model Integration" and click "Apply" | Takes effect in about 15 seconds |

## 3. Sandbox Boundary

| Control | Default | Configuration |
|---|---|---|
| CPU quota | 2 cores | `[sandbox_pool] cpu_cores` |
| Memory quota | 2 GB | `[sandbox_pool] mem_gb` |
| Process count limit | 256 | `[sandbox_pool] pids_limit` |
| Idle recycle | 900 seconds | `[sandbox_pool] idle_recycle_sec` |
| Egress policy | `proxy` on fresh installs, `open` after upgrade | `[egress] mode` |

The egress policy is the most important gate for the sandbox:

- `open`: the container has a default route and can reach the network.
- `proxy`: the sandbox network is `--internal` with no default route, so only the egress proxy (dual-homed) reaches
  the public network, and `egress-allow.txt` provides domain allowlisting; `HTTP_PROXY` is injected into the
  container.

Production should use `proxy` with a minimal allowlist. The switch is an explicit action:

```bash
agentstack-ctl config set egress mode proxy
# Or: portal "System Settings → Egress Allowlist"
```

## 4. Multi-user Isolation

Isolation is not applied as filtering in the application layer but at two levels: **identity injection + workspace
subtree**.

| Level | Mechanism |
|---|---|
| Identity | The server resolves the user from the session; any identity the client claims is discarded |
| Files | Tool reads and writes are confined to that user's `/workspace/users/<uid>/` subtree |
| Sandbox | A separate container per user, with no volumes shared between containers |
| Database | Business data carries a `user_id` column, and queries always apply it |

Isolation effectiveness can be verified with `crossuser_check`: attempt to read user B's artifacts as user A, which
must fail. See [Multi-user and Isolation](12-multiuser.md).

> **What is out of scope** The system does not claim "strong multi-tenant isolation". Users within one instance share
> the PostgreSQL server and the orchestrator process, and the isolation goal is **preventing accidental operations and
> unauthorized reads**, not resisting a malicious tenant's attack. When strong isolation is required, deploy a
> separate instance per tenant.

## 5. SSH Operations MCP

`sshmcp` provides remote command execution and is the highest-risk tool. Protection has three levels:

| Level | Mechanism |
|---|---|
| Policy mode | `[security] ssh_policy = enforce` enables rule interception |
| Rule packs | `ssh_rule_packs` defaults to `base,critical_paths,db` — basic dangerous commands, writes to critical paths, direct database access |
| Target allowlist | When `ssh_allow_hosts` is non-empty, only the listed hosts may be connected |

Under `enforce`, a matching rule rejects execution and requires explicit confirmation rather than silently allowing
it. Changing policy packs requires an orchestrator restart.

## 6. Known Limitations

The following are explicit capability boundaries; evaluate them before deployment.

| Limitation | Impact | Mitigation |
|---|---|---|
| Portal and orchestrator listen on the internal network only, without TLS | Plaintext transport, sniffable on the same segment | Terminate TLS at a reverse proxy in front; expose only inside a trusted network |
| Portal authentication is CAPTCHA + session, not SSO | No enterprise directory integration | Put an OIDC proxy in front when SSO is required |
| Audit logs are local files | No centralized collection | Connect a log collector (filebeat / vector) |
| Mock mode does not distinguish authentication | Intended for loopback tests only, must not be used in production | Keep `inference_mode = real` in production |
| The sandbox is not strongly isolated | Shares the host kernel | For high-security scenarios, use dedicated nodes or a stronger isolation runtime |
| No secret custody is provided | Credentials exist as files | Integrating a vault or KMS requires custom work |

## 7. Reporting Security Issues

Do not open a public issue for a security problem. Report it privately using the method in `SECURITY.md`, including
reproduction steps and an impact assessment. The project confirms the issue, fixes it, and discloses it afterwards.

---

← [Development and Extension](24-development.md) ｜ [Troubleshooting Guide](26-troubleshooting.md) →
