# Agent Console

[简体中文](../zh/06-console.md) ｜ **English**


> The Agent Console (`/console`) is where business users interact with the agent directly, and it is the live demonstration of the entire orchestration chain.

## 1. Interface Layout

The console page uses a three-column layout:

| Area | Contents |
|---|---|
| Left column · Session list | "Agent Workbench" title, new session button, history of sessions |
| Center column · Conversation | Message stream plus an input box at the bottom (Enter sends, Shift+Enter inserts a newline) |
| Right column · Side panel (two tabs) | "Knowledge base retrieval" and "Artifact downloads": search the knowledge base without leaving the conversation; generated files are listed in real time and can be downloaded with one click |

## 2. Starting a Conversation

1. Enter a task in the input box at the bottom, for example: *"Compute exactly what 173 times 891 is, using python"*.
2. Press Enter to send (Shift+Enter inserts a newline).
3. The agent goes through planning → tool calls → answer generation, and the answer reflects the tool results.

> **It decides which tool to use on its own** There is no need to name a tool. The orchestrator plans autonomously from the task: arithmetic goes to python in the sandbox, research goes to knowledge base retrieval, and file access goes to the file system tools.

## 3. Highlight: Execution Flow and Performance Layout Visualization

The Agent Console is not a black-box question-and-answer box — skill retrieval, model decisions, and tool calls are visible in every turn, and a **session execution layout diagram** with latency and resource usage analysis is generated at the top. This screen shows at a glance how the agent actually runs and where the overhead goes.

| Visualization | Contents |
|---|---|
| **Execution step bar** | Each turn shows "Execution (N steps, click to expand)", listing skill retrieval hits, model decisions, and tool executions as three kinds of cards, each with its latency and execution target; expanding shows the model's reasoning and each tool's arguments and results |
| **Session execution layout (flow diagram)** | A per-turn node diagram at the top of the conversation area (plan → execute → answer) with latency labeled directly on the nodes, details on hover, and the ability to switch between past turns |
| **Performance cards** | Two cards side by side below the diagram: `orchestrator · CPU` (peak / mean / peak memory) and `LLM tokens (Langfuse)` (total / input / output); below them, a processing-time comparison bar that breaks the chain down by latency share |

> **Consistent with the loopback measurement** This diagram is the visual form of the v3.6 primary metric (CPU ms/request): "waiting for inference" dominates and "orchestration overhead" is a rounding error. When discussing hardware choices it shows directly that GPU inference capacity is the anchor of capacity planning, while the CPU side can be estimated with the extrapolation formula from the loopback test.

## 4. Orchestration Chain of a Task

Each conversation follows a fixed ReAct loop in the orchestration layer:

plan → execute tools → (more loops when needed) → answer

| Stage | What it does |
|---|---|
| plan | Understand the task, break it into steps, decide which tools to call |
| execute | Call tools as planned (sandbox execution / retrieval / file read-write / database queries) |
| answer | Aggregate tool results and produce the final answer (with source citations when retrieval was involved) |

## 5. Multi-Turn Conversation

Session history is kept in the browser (session memory); within a session the agent sees the preceding turns and supports reference resolution and constraint retention.

> **Multi-turn support was the key fix in v3.5** In earlier versions the second turn had "no idea the first turn existed", which was a functional defect. After the v3.5 fix the second turn can refer to constraints from the first, and the `multi_turn_constraint` criterion plus a 20-turn retention baseline were added.

## 6. Knowledge Base Retrieval Side Panel

The right column of the console embeds a knowledge base retrieval panel for ad hoc verification during a conversation:

- Entering keywords immediately returns matching knowledge chunks (relevance, source, full-text preview).
- Results can be copied with one click and pasted into the conversation as additional context.
- The panel is injected by the Portal layer and does not intrude into ChatUI internals, so ChatUI upgrades are unaffected.

## 7. Artifact Downloads

When a task produces files (such as docx or reports), the artifact panel lists them and allows download. Artifacts actually live on the sandbox node and the Portal retrieves them across nodes (on a single-machine deployment it uses the local path and skips ssh).

> **The artifact panel is resizable** The side panel width can be dragged between 240 and 720 px, and a double click restores the default width; the width is remembered in localStorage. Artifact rows use a two-line grid with the file name on its own first line, so the name is not squeezed to zero width and lost in narrow layouts.

## 8. API Notes

The console calls the orchestrator's unified task endpoint behind the scenes, which also makes scripted use straightforward:

```
curl -s -X POST http://<orchestrator-host>:8000/task \
  -H "Content-Type: application/json" \
  -d '{"query":"Compute exactly what 173 times 891 is, using python","user_id":"demo_001"}'
```

The console footer lists the endpoint, the chain, and the observability address (for example `POST /task`, `plan → tool registry (5 tools) → answer`, `Langfuse 3000`) for cross-checking during troubleshooting.

---

← [Test Center and Test Suites](05-testcenter.md) ｜ [Knowledge Base](07-knowledge.md) →
