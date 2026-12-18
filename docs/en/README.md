# AgentStackDyno Documentation (English)

[简体中文](../zh/README.md) ｜ **English**

This directory holds the complete English documentation, 20 pages in total: 13 user-guide chapters
ordered as *understand → deploy → use → operate*, and 7 developer references for integration and extension.

## User guide

| # | Chapter | Contents |
|---|---|---|
| 01 | [Product Positioning and Capability Map](01-overview.md) | What problem the system solves, how capabilities are layered, how it differs from platform-style products |
| 02 | [Architecture and Component Contracts](02-architecture.md) | Four-node separated topology, 15 component contracts, inventory data model, deployment engine |
| 03 | [Deployment Guide](03-deploy.md) | Full path for single-machine all-in-one provisioning: preparation, five wizard steps, acceptance |
| 04 | [Portal Overview](04-portal.md) | Portal navigation, overview page blocks, environment state badges |
| 05 | [Test Center and Test Suites](05-testcenter.md) | Starting a test run, 136 tasks in 10 suites, criteria system, loopback testing |
| 06 | [Agent Console](06-console.md) | Three-column layout, execution visualization, orchestration chain, multi-turn dialogue |
| 07 | [Knowledge Base](07-knowledge.md) | RAG pipeline (parse / chunk / embed), knowledge page, kbctl |
| 08 | [Observability](08-observability.md) | Observability page, Langfuse tracing, report system, metric collection |
| 09 | [Operations](09-ops.md) | Environment detection, two reset levels, version upgrades, MCP service operation |
| 10 | [System Settings](10-settings.md) | Model onboarding, inference mode switching, skill and user management |
| 11 | [FAQ](11-faq.md) | Deployment, usage, observability and configuration questions, plus a general triage principle |
| 12 | [Multi-user and Isolation](12-multiuser.md) | User model, server-side identity injection, sandbox container pool, isolation matrix |
| 13 | [Cluster Scaling](13-scale.md) | Runtime scale out and in: eight-step pipeline and four scale-in guardrails |

## Developer reference

| # | Chapter | Contents |
|---|---|---|
| 20 | [HTTP API Reference](20-api.md) | Orchestrator task endpoints, portal API groups, request and response contracts |
| 21 | [CLI Reference](21-cli.md) | taskrun, kbctl, registry, deployment wizard, mock tooling |
| 22 | [Configuration Reference](22-configuration.md) | Section-by-section description of the central configuration file |
| 23 | [Test Task and Criteria DSL](23-test-dsl.md) | Task JSON structure, 16 criterion kinds, authoring and self-check workflow |
| 24 | [Development and Extension](24-development.md) | Code layout, four extension points, documentation build, test and commit conventions |
| 25 | [Security Model](25-security.md) | Threat model, credential handling, sandbox boundary, known limitations |
| 26 | [Troubleshooting Guide](26-troubleshooting.md) | Symptom-driven decision trees and evidence-gathering commands |

## Reading paths

| Goal | Start here |
|---|---|
| Understand what this is | [01 Product Positioning and Capability Map](01-overview.md) |
| Get it running on one machine | [03 Deployment Guide](03-deploy.md) |
| Write your own test tasks | [23 Test Task and Criteria DSL](23-test-dsl.md) |
| Integrate over HTTP | [20 HTTP API Reference](20-api.md) |
| Keep it healthy | [09 Operations](09-ops.md) → [26 Troubleshooting Guide](26-troubleshooting.md) |
| Add a component, criterion, or frontend change | [24 Development and Extension](24-development.md) |

## Conventions

- Commands are written for a POSIX shell. `<orchestrator-host>`, `<sandbox-host>` and similar tokens
  are placeholders to be replaced with real addresses.
- Every code block is ready to copy and run, except where an angle-bracket placeholder appears.
- Documentation is generated from Markdown, and the browsable HTML manual is a build artifact.
  Edit the Markdown, never the HTML — HTML changes are overwritten on the next build. See
  [24 Development and Extension](24-development.md#documentation-build).
- The English and Chinese trees use identical file names and ordering. Swap `en` for `zh` in any URL
  to read the same page in the other language.
