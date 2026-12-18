# Troubleshooting Guide

[简体中文](../zh/26-troubleshooting.md) ｜ **English**

This page is organized by **symptom**; each section gives a decision path and evidence-gathering commands. The
division of labor with the [FAQ](11-faq.md) is: the FAQ answers "how do I use this feature", while this page answers
"it is broken, where do I look first".

## 1. General Evidence-gathering Order

For any failure, narrow the scope with these five checks before entering a specific section.

```bash
# 1. Is the version right
curl -s http://127.0.0.1:8200/api/version

# 2. Are the three services alive
systemctl is-active agent-portal agent-orchestrator agent-litellm

# 3. Are the orchestrator dependencies ready
curl -s http://127.0.0.1:8000/health/ready

# 4. Are component registrations consistent
python3 -m engine.registry list

# 5. Recent errors
journalctl -u agent-orchestrator -n 80 --no-pager
journalctl -u agent-portal -n 80 --no-pager
```

## 2. The Page Will Not Open

| Symptom | Check first | Action |
|---|---|---|
| Browser cannot connect to `:8200` | `ss -ltnp \| grep 8200` | Process absent → `systemctl restart agent-portal`; port taken → change the `PORT` environment variable |
| The page is blank | Errors in the browser console | Static asset 404s usually mean a version mismatch; restart the portal. If it is still blank, check whether `/api/health` returns 200 |
| Login keeps redirecting back to the login page | Session cookie not written | Check whether the browser blocks cookies; a reverse proxy must pass `Set-Cookie` through |
| The CAPTCHA does not render | `/api/captcha/new` errors | Check the portal log; usually drawing fails because a font is missing |

## 3. Task Calls Return 401

The orchestrator `/task` endpoint enforces `X-Internal-Token`; a missing header or a mismatched value always returns
401.

```bash
# Confirm the token in the configuration
grep -A2 '^\[orchestrator\]' /etc/agentstack/agentstack.conf | grep internal_token

# Verify manually
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8000/task \
  -H "Content-Type: application/json" -H "X-Internal-Token: <token>" \
  -d '{"query":"ping"}'
```

The common root cause of 401s across the whole portal: **`internal_token` was edited by hand but only one service was
restarted**. Both places must agree.

## 4. The Task Is Accepted but No Answer Appears

Work through the chain in order; each hop can be verified independently.

| Hop | Verification | Action on failure |
|---|---|---|
| Portal → orchestrator | `curl /health/ready` | Dependencies are not ready; check which item in the response body is false |
| Orchestrator → gateway | `curl http://127.0.0.1:4000/health/liveliness` | `systemctl restart agent-litellm` (about 35 seconds of warm-up after restart) |
| Gateway → model backend | Portal "System Settings → Model Integration → Self-check" | Endpoint unreachable, or the api_key is wrong |
| Orchestrator → tools | `journalctl -u agent-orchestrator \| grep '\[mcp\]'` | An "attach failed (isolated)" entry means that tool was isolated; functionality is degraded but not fatal |

> **The model takes a long time to produce text** Check `inference_mode` first. If it is stuck on `mock` while the
> mock service is not running, the conversation waits indefinitely. "System Settings → Inference Mode" in the portal
> switches back to real inference.

## 5. All Sandbox Tasks Time Out

| Check | Command | Criterion |
|---|---|---|
| The sandbox runner is alive | `curl http://127.0.0.1:8100/docs` | Should return HTML |
| The container pool has headroom | `docker ps \| grep sandbox \| wc -l` | New tasks queue once the count approaches `max_containers` |
| A single container has enough resources | `docker stats --no-stream` | CPU pinned at 100% means the quota is too low, especially for heavy tasks |
| The image exists | `docker images \| grep agent-sandbox` | If missing, `docker build -t agent-sandbox:py311-v25 sandbox/` |

The `heavy_tasks` suite saturates sandbox CPU by design, so timeout thresholds must be set for the worst case. If
only heavy task tests time out, raise `[sandbox_pool] cpu_cores` before suspecting the system.

## 6. Knowledge Base Search Returns Nothing

```bash
# Is there anything in the store
python3 knowledge/kbctl.py list --json | head

# Is the embedding service alive
curl -s http://127.0.0.1:8081/health

# Verify by searching directly
python3 knowledge/kbctl.py search "any keyword" -k 3
```

Common causes: the store is empty (it starts empty and corpus must be uploaded first), `min_score` is too high
(default 0.35), the embedding service is not running, or the model file md5 does not match.

## 7. The Test Run Is Rejected at Start

| Message | Cause | Action |
|---|---|---|
| A test run is already in progress | Global mutex | Wait for the current run to finish, or cancel it under "Run Monitor" |
| Suite does not exist | `--suite` used a wrong name | Run `python3 tasks/taskrun.py list` to see the actual suite names |
| Task file is missing a field | Invalid task JSON structure | Run `python3 tasks/taskrun.py show <ID>` to see the parse result |

## 8. Reports Are Missing

Reports are written to the `reports/` directory, and the portal reads directly from it.

```bash
ls -lt reports/ | head
```

- No report was generated: the run used `--no-report`, or the run was interrupted.
- The report is listed but opens blank: usually the report file was moved, or its name contains special characters.
- The run completed but report ownership is mixed up: under `--vusers`, reports carry a multi-user view, and
  splitting them per user is expected.

## 9. Behavior Is Abnormal After an Upgrade

```bash
# The version string must match in all three places
cat /opt/agentstack/VERSION
curl -s http://127.0.0.1:8200/api/version
python3 -c "import sys; sys.path.insert(0,'orchestrator/app'); print(open('orchestrator/VERSION').read().strip())"
```

Mismatched version strings are the most common sign of leftover state from an upgrade. The final check of the
provisioning script compares them strictly; manual upgrades easily skip it.

Unapplied schema migrations also cause "field not found" errors:

```bash
ls /opt/agentstack/migrations/
# Apply the missing migrations by hand in directory order, or re-run the provisioning script
```

## 10. Choosing Between the Two Reset Levels

When changes have become unmanageable, choose a reset level by blast radius instead of restarting services one by
one.

| Level | What it does | Duration | Use when |
|---|---|---|---|
| L1 light | Clears runtime state: containers, volumes, logs, job directories; keeps code and configuration | Minutes | The environment was polluted by test runs or debugging |
| L2 full | Wipes to bare metal and redeploys: clears `/etc/agentstack`, `/opt/agentstack`, images and units | Hours | Configuration was scrambled or component versions are mismatched |

**L2 destroys the portal itself**, which is why the wizard is designed to "run and stop"; do not expect it to run
persistently. See section 3 of [Operations](09-ops.md).

## 11. What to Prepare Before Asking

Attach these four items when filing a question; they save a round trip:

1. The version string (all three places) plus the deployment shape (single node / four nodes).
2. The complete output of `curl /health/ready`.
3. The last 80 log lines of the relevant service (`journalctl -u <unit> -n 80`).
4. Reproduction steps, expected result and actual result.

---

← [Security Model](25-security.md) ｜ [Back to Documentation Home](README.md) →
