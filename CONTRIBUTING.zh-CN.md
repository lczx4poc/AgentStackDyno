# 参与贡献

[English](CONTRIBUTING.md) ｜ **简体中文**

## 开发环境

- Python 3.11.x（硬性要求）、Docker ≥ 24（含 compose 插件）、Node.js 20.x
- 部署路径与版本矩阵见 `README.md` 与 `THIRD-PARTY.md`

## 提交前自检

```bash
# 语法与导入体检（覆盖全部自研包）
python3 -m compileall -q auditlib engine mcpbridge mock orchestrator portal tasks tb2

# 单元测试
python3 -m unittest discover -s tests/unit -p 'test_*.py'

# 契约校验（需已装配环境）
python3 -m engine.contract_check --strict

# 夹具卫生：非零退出即表示发现明文凭据
python3 -m mock.sanitize --check mock/fixtures
```

## 约定

1. **不提交凭据**：口令、token、私钥一律走环境变量或 `/etc/agentstack/*.env`（0600）。
   推送前跑上面的夹具卫生检查，命中即视为阻断项。
2. **不提交二进制**：镜像包、wheel、模型权重、Node 运行时一律不入库，见 `.gitignore`。
3. **新增数据表**必须同时写入 `release/migrations/` 并更新结构指纹，
   否则装配时的迁移校验会拒。
4. **新增 MCP 工具**需同步四处：`contracts/` 下的契约、`mcp_config.json`、
   systemd 单元文件，以及工具注册的入参 schema。
5. 提交信息用中文或英文均可，但需说明**为什么改**，而不只是改了什么。

## 分支与 PR

- 从 `main` 切分支。PR 描述里写清动机、影响面、验证方式（命令与结果）。
- 涉及装配流程的改动，请在 PR 中附一次全新安装的验证输出。
- 文档改动请改 `docs/` 下的 Markdown。`manual/` 下的 HTML 是构建产物，
  由 `python3 docs/build_manual.py` 重新生成。
