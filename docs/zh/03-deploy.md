# 部署指南

**简体中文** ｜ [English](../en/03-deploy.md)


> 从一台裸系统到 15 个组件全部就绪的完整路径。主路径是「部署向导五步」。

主路径 **Web 向导 :8300** · 备选 **deployctl CLI** · 部署载荷**按需装配**

> **两条部署路径，先选对入口**　本页描述的是**离线部署载荷**的部署形态（内含镜像快照与 wheel，零外网依赖）。  从本仓库源码起步时没有这些离线资产，请走**在线装配**路径：`python3 wizard.py`  （Web 向导，:8300）或 `sudo bash prepare_components.sh`（命令行）。  两者调用同一套组件装配逻辑，差别只在依赖来源——在线拉取 与 离线包内置。

## 一、部署前准备

| 项 | 要求 |
|---|---|
| 节点 | 至少 1 台（all-in-one），推荐 4 台（四角色分离）；均为 root 可达、内网互通 |
| 操作系统 | Linux，时区统一为 Asia/Shanghai，节点间内网对时 |
| 部署载荷 | `AgentStackDyno_YYYYMMDD_vX.Y.tar.gz`，离线自包含 |
| 网络 | 零外网依赖：镜像、wheels、代码全部内嵌包内 |
| 凭据 | 各节点 root 凭据；集群间建议配置 ed25519 互信 |

## 二、部署载荷结构

部署载荷是「离线自包含」的硬原则产物：解压即用，不依赖任何公网资源。

| 内容 | 说明 |
|---|---|
| `images-registry.tgz` | 私有镜像仓存储快照（约 1.7 G），解压即入库 |
| `wheels/` | 各组件 Python 依赖 wheels（统一 python3.11 口径），离线安装 |
| `code/` | 组件代码包（orchestrator / portal / knowledge / engine 等） |
| `contracts/` | 组件契约 YAML（权威目录 `/opt/agentstack/contracts`） |
| `release/` | 向导本体（`:8300` 服务）与 `VERSION` 文件 |

> **部署载荷禁带运行时状态**　包内禁止混入 `portal/ deploy_jobs/ wizard_state/ wizard_logs/ reports/` 等运行时目录——这些是现场状态，不应随包分发。

## 三、部署向导五步（主路径）

向导是独立服务（默认 `:8300`），由 `agent-bootstrap` 拉起。它既是部署入口，也是环境重置入口——因为 L2 重置会销毁 Portal 自身，所以向导必须独立于被管理对象。

① 环境判别 → ② 添加节点 → ③ 生成配置 → ④ 执行部署 → ⑤ 部署自检

| 步 | 动作 | 要点 |
|---|---|---|
| ① 环境判别 | 向导自动识别 fresh / deployed / partial | fresh 开放全新部署；deployed 折叠向导；partial 仅放行全量重置 |
| ② 添加节点 | 为每类角色添加一条节点记录（名称 + IP + 角色套餐） | 四角色套餐互不重叠；all-in-one 需四条同名不同名的记录 |
| ③ 生成配置 | 按 inventory 生成集群配置，写入 `agentstack.conf` | 此步即产生 partial 中间态（已 generate 未 install） |
| ④ 执行部署 | 引擎按契约安装 13 个组件，逐组件显示状态 | 每步 check → run → 复查，幂等可续跑 |
| ⑤ 部署自检 | 健康检查与版本串校验 | 版本串必须与包名严格一致，不一致即判定旧现场 |

### 向导的手动启动与重启后自启问题

部署向导**不是常驻服务**，而是部署时临时拉起的进程。其 systemd 单元名为 `agent-bootstrap`，性质为 **static（不可 `enable`）**——因此**机器重启后向导不会自启**，需要手工拉起。其余常驻单元（`agent-orchestrator` / `agent-portal` / `agent-litellm` / `agent-embedding`）均为 `enabled`，重启后会自动恢复，所以现象是「各服务基本正常，但部署向导连不上」。

重启后用以下命令启动向导：

```
cd /opt/agentstack/release/deploy_tools && bash start.sh

# 访问：http://<本机IP>:8300/
# 停止：pkill -f deploy_tools/wizard.py
```

> **代码位置容易搞错**　：向导代码在 `release/deploy_tools/wizard.py`，  **不在** `/opt/agentstack/deploy_wizard/`（后者是空目录）。

> **历史问题（已修复）**　：旧版 `start.sh` 连续执行第二次会报   `Failed to start transient service unit: Unit agent-bootstrap.service already exists.`   根因是 `systemd-run --collect` 创建的瞬态单元停止后，  `/etc/systemd/system/agent-bootstrap.service` 仍作为 static 单元残留，下次 systemd-run 撞同名即失败——  即**该脚本原本只能成功一次，重启后必然失败**。现版已做两处修复：启动前先  `systemctl stop` + `reset-failed` 清理残留单元；  systemd-run 失败时**自动回退 nohup 直启**（旧版仅在 systemd-run 不存在时才回退）。  若看到提示「systemd-run 启动失败，回退 nohup 直启」属正常回退，向导仍会正常起来。

> **是否该改成开机自启**　：向导在安装过程中需要能自由停启（例如 L2 全量重置会销毁 Portal 自身），  故有意设计为「用完即停」。若确需常驻自启，建议另建一个 enabled 单元并让向导支持幂等重复启动，  而不要直接修改现有 `agent-bootstrap` 的 transient 语义。

## 四、all-in-one 单机部署要点

把四类角色的 IP 全部填成同一台机器，即得到单机部署。除「节点名互异 + 四角色齐全」两条硬规则外，还需注意四类适配点（历史上均已修复）：

| # | 适配点 | 处理方式 |
|---|---|---|
| 1 | NFS 自挂载成环 | 客户端判断增加 `ip == server_ip` 即跳过，避免服务端挂载自身 |
| 2 | Prometheus targets | 改为按 inventory 动态生成，不再烙死集群 IP |
| 3 | sandbox 网段冲突 | 固定网段创建失败时回退为 docker 自动分配 |
| 4 | Langfuse 端口撞车 | langfuse-web 改 13000、langfuse-redis 改 16379，URL 同步 |

> **关于 partial 误报**　向导首页若在「已 generate、未 install」的合法中间态下出现「检测到部署残留」横幅，属展示层拦截。两条出路：UI 上走全量重置后重新填写，或直接以 API 驱动部署流程（`/api/install` 本身不校验 tier 状态）。

## 五、命令行部署（备选路径）

引擎同时提供 CLI 主路径，适合自动化与批量场景：

```
# 1. 解包并进入部署载荷目录
tar xzf AgentStackDyno_YYYYMMDD_vX.Y.tar.gz && cd AgentStackDyno_*

# 2. 导入镜像到本地 registry（解压即入库）
# 3. 按 inventory 规划并安装
python3 deployctl plan
DEPLOY_YES=1 python3 deployctl install

# 4. 只装单个组件（幂等可续跑）
DEPLOY_YES=1 python3 deployctl install --only knowledge

# 5. 查看状态 / 卸载
python3 deployctl status
python3 deployctl destroy
```

## 六、部署后验收

| 验收项 | 标准 |
|---|---|
| 组件安装 | 13/15 组件 PASS，零 FAIL |
| 幂等性 | 二次 install 全部「已满足，跳过」 |
| 版本一致性 | `release/VERSION` 与 Portal 对外版本串一致 |
| 端到端对话 | 发一条任务，编排器正常返回并落报告 |
| 功能抽测 | 抽测用例与既有基线持平，无回归 |

> **版本校验四层防线**　`VERSION` 文件 → `start.sh` 阻断 → 向导 preflight 特征 block → 前端红框。四层共同杜绝「旧包误部署」。

> **升版提醒**　升级 `VERSION` 后必须**同时重启 `agent-bootstrap` 与 `agent-portal`**——版本串是进程启动时的常量，不重启不生效。

---

← [架构与组件契约](02-architecture.md) ｜ [门户总览](04-portal.md) →
