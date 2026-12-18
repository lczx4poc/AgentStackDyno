# FAQ

[简体中文](../zh/11-faq.md) ｜ **English**


> Pitfalls the project has actually hit, arranged as a troubleshooting table of symptom → root cause → resolution.

## 1. Deployment Issues

| Symptom | Root cause | Resolution |
|---|---|---|
| plan reports "required dependency not deployed: portal → datastore" | In an all-in-one scenario the records for the four roles share a name, get collapsed, and the data role is lost | The four node names must all differ; all four role records are required |
| The wizard home page shows a "deployment residue detected" banner and the configuration wizard is collapsed | The legitimate generated-but-not-installed state is misjudged as partial | Run a full reset from the UI and re-enter the values, or drive the deployment through the API |
| nfs-server will not start (RequiresMountsFor cycle) | In all-in-one the node self-mounts the NFS server at the same IP | Fixed: the client check now skips when `ip == server_ip` |
| The sandbox reports `Pool overlaps` | The fixed 172.18.0.0/16 conflicts with the observability network | Fixed: when creating the fixed subnet fails, the system falls back to docker's automatic allocation |
| Langfuse port collision | 3000 / 6379 are occupied when everything shares one machine | Fixed: langfuse-web moved to 13000 and redis to 16379 |
| Portal still shows the old version after deployment | The version string is a constant fixed at process startup and the process was not restarted | After bumping VERSION, restart `agent-bootstrap` and `agent-portal` together |

## 2. Usage Issues

| Symptom | Root cause | Resolution |
|---|---|---|
| The second turn "does not know what was said in the first" | Early versions lacked multi-turn memory (a functional defect) | Fixed in v3.5; use Langfuse to check whether the second turn's messages contain the first turn's content |
| Knowledge base search returns content even for "what's for lunch" | Low-scoring chunks were not filtered | The system sets `min_score=0.35` and returns an explicit "not found" below it; if the problem persists, check the threshold in conf |
| A document cannot be found after upload | The file was never actually ingested, or the format is unsupported | Confirm the format is one of the five; check the document list to see whether the chunk count is greater than 0; re-uploading the same file is skipped because of sha idempotence |
| A PDF yields 0 chunks after ingest | A scanned file has no text layer | OCR is not promised in the first release; run OCR first or use a PDF that has a text layer |
| The test run button does nothing | Global mutual exclusion: another test run is already running | Wait for the current run to finish, or stop it first and then start one |
| Artifact file names are truncated | The side panel is too narrow | Drag the panel handle to widen it (double-click to reset); artifact rows now use a two-line grid so they never collapse to zero width |

## 3. Observability Issues

| Symptom | Root cause | Resolution |
|---|---|---|
| Langfuse traces endpoint returns 404 | v4 runs in events_only mode and the traces endpoint has been removed | Use `/api/public/v2/observations?name=xxx` instead |
| A health check returns 200 but the service is actually down | Another service occupies the port and also returns 200 (a false pass) | The system now layers identity checks on top; when troubleshooting, confirm that the response headers and body come from the target service |
| Average CPU is low but the system is still slow | Agent load is bursty, so the average badly understates it | Look at peak core count and CPU ms/request, not the average |
| All observability history is gone after an L2 reset | Monitoring time-series data is outside the destroy retention scope | Export the data before resetting; an L1 reset backs up the business database to NFS automatically |

## 4. System Settings

System settings (model access, skill management, host credentials, inference mode) now have their own chapter; see [Chapter 10](10-settings.md) · System Settings. Operations such as changing the inference endpoint should preferably be completed in System Settings → Model Access (browser UI only, zero SSH); a connectivity self-check (a `/v1/models` probe) runs before saving, and LiteLLM applies the change live afterwards.

> **Cannot switch back to real inference?** On a freshly deployed environment with an empty PostgreSQL `model_endpoints` table, switching back to real inference fails (fixed in v3.6): the system restores endpoints automatically from the `.bak_inf` backup taken before the switch. If it still fails, check whether an endpoint is registered in the Model Access card.

## 5. General Troubleshooting Principles

- **Evidence first, action second** — locate the root cause with Langfuse traces, health-check results, and ledger state; never change configuration on a guess.
- **All features green does not mean it runs** — a grepped feature only proves "the code exists"; an import smoke test, a real startup, and end-to-end verification are still required.
- **Empty environments lie** — validating on an empty environment hides idempotence and skip-related defects; always include an environment that carries historical data.
- **Layout changes need screenshots** — width and layout changes must be verified against screenshots from a real browser; JS assertions report "intact" incorrectly in zero-width cases.

> **Still stuck?** The full version record is in `CHANGELOG.md` at the repository root; file new defects as an issue with reproduction steps.

---

← [System Settings](10-settings.md) ｜ [Multi-user and Isolation](12-multiuser.md) →
