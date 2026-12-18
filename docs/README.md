# AgentStackDyno Documentation

This directory contains the project documentation in two languages. Both language trees carry the same
file names and the same chapter order, so a page can always be located by substituting `zh` for `en`
(or the other way round) in the URL.

| Language | Entry point | Notes |
|---|---|---|
| English | [docs/en/README.md](en/README.md) | 20 pages: 13 user-guide chapters + 7 developer references |
| 简体中文 | [docs/zh/README.md](zh/README.md) | 20 篇：13 章用户指南 + 7 篇开发者参考 |

## Layout

```
docs/
├── README.md                 # this file (language selector)
├── zh/                       # 简体中文
│   ├── README.md             # index and reading paths
│   ├── 01-overview.md        # 01-13: user guide
│   ├── ...
│   ├── 13-scale.md
│   ├── 20-api.md             # 20-26: developer references
│   ├── 21-cli.md
│   ├── 22-configuration.md
│   ├── 23-test-dsl.md
│   ├── 24-development.md
│   ├── 25-security.md
│   └── 26-troubleshooting.md
└── en/                       # same tree, English
```

## Reading paths

| You want to | Start here |
|---|---|
| Understand what the project does | [01 Overview](en/01-overview.md) |
| Install it on a single machine | [03 Deployment](en/03-deploy.md) |
| Write your own test tasks | [23 Test task and criteria DSL](en/23-test-dsl.md) |
| Integrate with the HTTP API | [20 HTTP API reference](en/20-api.md) |
| Operate and troubleshoot a running instance | [09 Operations](en/09-ops.md), [26 Troubleshooting](en/26-troubleshooting.md) |
| Extend the platform (new component, new criterion) | [24 Development and extension](en/24-development.md) |

The same table is available in Chinese at [docs/zh/README.md](zh/README.md).

## Conventions

- Commands are written for a POSIX shell. Host names in examples (`<orchestrator-host>`, `<sandbox-host>`)
  are placeholders; substitute your own.
- Every code block is copy-paste ready except where a placeholder appears inside angle brackets.
- The documentation is generated from Markdown. To rebuild the browsable HTML manual, see
  [24 Development and extension](en/24-development.md#documentation-build).
