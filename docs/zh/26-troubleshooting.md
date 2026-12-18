# 排障手册

**简体中文** ｜ [English](../en/26-troubleshooting.md)

本文按**症状**组织，每节给出判定路径与取证命令。与 [常见问题](11-faq.md) 的分工是：FAQ 回答
「这个功能怎么用」，本文回答「它坏了，先看哪里」。

## 一、通用取证顺序

任何故障都先用这五条把范围缩小，再进具体章节。

```bash
# 1. 版本对不对
curl -s http://127.0.0.1:8200/api/version

# 2. 三个服务活着吗
systemctl is-active agent-portal agent-orchestrator agent-litellm

# 3. 编排器依赖就绪吗
curl -s http://127.0.0.1:8000/health/ready

# 4. 组件登记一致吗
python3 -m engine.registry list

# 5. 最近报错
journalctl -u agent-orchestrator -n 80 --no-pager
journalctl -u agent-portal -n 80 --no-pager
```

## 二、页面打不开

| 现象 | 先查 | 处置 |
|---|---|---|
| 浏览器连不上 `:8200` | `ss -ltnp \| grep 8200` | 进程不在 → `systemctl restart agent-portal`；端口被占 → 改 `PORT` 环境变量 |
| 打开是白屏 | 浏览器控制台报错 | 静态资源 404 多为版本不匹配，重启门户；仍白屏看 `/api/health` 是否 200 |
| 登录后一直跳回登录页 | 会话 Cookie 未写入 | 检查浏览器是否禁用 Cookie；反向代理需透传 `Set-Cookie` |
| 验证码不显示 | `/api/captcha/new` 报错 | 看门户日志；多为字体缺失导致绘图失败 |

## 三、任务调用返回 401

编排器 `/task` 强制校验 `X-Internal-Token`，缺头或值不符一律 401。

```bash
# 确认配置里的令牌
grep -A2 '^\[orchestrator\]' /etc/agentstack/agentstack.conf | grep internal_token

# 手工验证
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8000/task \
  -H "Content-Type: application/json" -H "X-Internal-Token: <令牌>" \
  -d '{"query":"ping"}'
```

门户侧全部 401 的常见根因：**手工改过 `internal_token` 但只重启了一个服务**。两处必须一致。

## 四、任务能提交但没有回答

按链路顺序排查，每一跳都能独立验证。

| 跳 | 验证 | 失败处置 |
|---|---|---|
| 门户 → 编排器 | `curl /health/ready` | 依赖未就绪，看返回体里哪项 false |
| 编排器 → 网关 | `curl http://127.0.0.1:4000/health/liveliness` | `systemctl restart agent-litellm`（重启后热身约 35 秒） |
| 网关 → 模型后端 | 门户「系统配置 → 模型接入 → 自检」 | 端点不可达或 api_key 错 |
| 编排器 → 工具 | `journalctl -u agent-orchestrator \| grep '\[mcp\]'` | 出现「挂接失败（已隔离）」说明该工具被隔离，功能降级但不致命 |

> **模型迟迟不出字**　先确认 `inference_mode`。若停留在 `mock` 但 mock 服务没起，
> 对话会一直等待。门户「系统配置 → 推理模式」可切回真实推理。

## 五、沙箱任务全部超时

| 检查 | 命令 | 判据 |
|---|---|---|
| 沙箱 runner 活着 | `curl http://127.0.0.1:8100/docs` | 应返回 HTML |
| 容器池有余量 | `docker ps \| grep sandbox \| wc -l` | 接近 `max_containers` 时新任务排队 |
| 单容器资源够不够 | `docker stats --no-stream` | CPU 打满 100% 说明配额不足，重任务题尤甚 |
| 镜像存在 | `docker images \| grep agent-sandbox` | 缺失则 `docker build -t agent-sandbox:py311-v25 sandbox/` |

`heavy_tasks` 套件本身就会把沙箱 CPU 拉满，超时阈值要按最坏情况给。若只有重任务题超时，
优先调 `[sandbox_pool] cpu_cores` 而非怀疑系统。

## 六、知识库检索为空

```bash
# 库里有东西吗
python3 knowledge/kbctl.py list --json | head

# 嵌入服务活着吗
curl -s http://127.0.0.1:8081/health

# 直接检索验证
python3 knowledge/kbctl.py search "任意关键词" -k 3
```

常见原因：库是空的（默认空库，需先上传语料）、`min_score` 阈值过高（默认 0.35）、
嵌入服务未起或模型文件 md5 不符。

## 七、跑测启动就被拒

| 提示 | 原因 | 处置 |
|---|---|---|
| 已有跑测在进行 | 全局互斥锁 | 等当前跑测结束，或到「运行监控」取消 |
| 套件不存在 | `--suite` 用了错误名称 | `python3 tasks/taskrun.py list` 看实际套件名 |
| 题目文件缺字段 | 任务 JSON 结构不合法 | `python3 tasks/taskrun.py show <ID>` 看解析结果 |

## 八、报告看不到

报告落盘在 `reports/` 目录，门户从目录直读。

```bash
ls -lt reports/ | head
```

- 报告没生成：跑测用了 `--no-report`，或跑测中断。
- 列表有、点开空白：多为报告文件被移动或名字含特殊字符。
- 跑测完成但报告归属错乱：`--vusers` 模式下报告会带多用户视图，按用户拆分属正常现象。

## 九、升级后行为异常

```bash
# 版本串三处必须一致
cat /opt/agentstack/VERSION
curl -s http://127.0.0.1:8200/api/version
python3 -c "import sys; sys.path.insert(0,'orchestrator/app'); print(open('orchestrator/VERSION').read().strip())"
```

版本串不一致是升级残留最常见的表现。装配自检会做严格比对，手工升级容易漏。

schema 迁移未执行也会导致「字段找不到」类错误：

```bash
ls /opt/agentstack/migrations/
# 按目录内顺序手工补跑缺失的迁移，或重新执行装配脚本
```

## 十、两档重置的选择

改到没法收拾时，按影响面选重置档位，而不是逐个服务重启。

| 档位 | 做什么 | 耗时 | 适用 |
|---|---|---|---|
| L1 轻量 | 清运行时状态：容器、卷、日志、job 目录，保留代码与配置 | 分钟级 | 环境被跑测或调试弄脏 |
| L2 全量 | 物理归裸后重新部署：清 `/etc/agentstack`、`/opt/agentstack`、镜像、单元 | 小时级 | 配置被改乱、组件版本错位 |

**L2 会销毁门户自身**，向导据此设计为「用完即停」，不要指望它常驻。详见 [运维操作](09-ops.md) 第三节。

## 十一、提问前请准备

提交问题时附上以下四项，能省掉一轮往复：

1. 版本串（三处）+ 部署形态（单机 / 四节点）。
2. `curl /health/ready` 的完整返回。
3. 相关服务最近 80 行日志（`journalctl -u <unit> -n 80`）。
4. 复现步骤与期望结果、实际结果。

---

← [安全模型](25-security.md) ｜ [返回中文文档首页](README.md)
