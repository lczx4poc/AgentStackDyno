# Security Policy

**English** ｜ [简体中文](SECURITY.zh-CN.md)

## Reporting a vulnerability

Please do **not** report security issues through public issues. Email the maintainers (see the repository
owner information) or use GitHub private vulnerability reporting (Security → Report a vulnerability).

Include in the report: affected version, reproduction steps, impact, and a suggested fix if you have one.
We acknowledge within 7 days and credit reporters after the fix ships, if you wish to be named.

## For deployers

This project is designed for **single-machine, internal-network** scenarios. The default configuration is
geared towards quick validation. Before putting it into production, at minimum complete the following:

1. **Replace every placeholder credential.** The first deployment generates random credentials through the
   wizard. If you deploy manually, every `change_me` value in `deploy/conf/agentstack.conf.example` must
   be replaced.
2. **Narrow the listening surface.** The MCP services (9303–9307), portal (8200) and wizard (8300) are
   reachable only from loopback or the internal network by default. Never expose them directly to the
   public internet.
3. **SSH execution is the highest-risk surface.** `agent-mcp-ssh` can execute commands. Restrict allowed
   hosts and command patterns through `[security] ssh_policy`, and use a least-privilege account rather
   than root.
4. **Credential storage.** Files under `/etc/agentstack/*.env` must be mode 0600 and owned by the account
   that runs the services.
5. **Auditing.** `auditlib/` records and forwards operations. Enable it in production and ship the records
   to centralized logging.

See the [Security Model](docs/en/25-security.md) for the full threat model and known limitations.
