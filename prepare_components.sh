#!/usr/bin/env bash
# AgentStackDyno 开源组件准备脚本（prepare_components.sh）
# 定位：从源码仓装配全量组件——组件 venv、系统依赖、数据库、配置渲染、
#       核心服务（网关/编排/门户/嵌入）、沙箱 Runner、Redis、mock、
#       观测栈（Prometheus/Grafana/Langfuse）、压测台（Locust）、集群台账。
# 用法一（推荐）：打开部署向导 http://<本机>:8300 图形化执行（wizard.py）
# 用法二（命令行）：env PG_PASSWORD=xxx OPENAI_BASE=http://x/v1 OPENAI_MODEL=m bash prepare_components.sh
# 开关：WITH_OBS=1 WITH_MOCK=1 WITH_LOCUST=1 WITH_SBX_IMAGE=1（传 0 关闭对应组件）
# 脚本幂等，可重复执行；建议 INSTALL_DIR 保持默认 /opt/agentstack。
set -euo pipefail

INSTALL_DIR=${INSTALL_DIR:-/opt/agentstack}
REPO_DIR=$(cd "$(dirname "$0")" && pwd)
PG_PASSWORD=${PG_PASSWORD:-}                          # 强烈建议显式指定
OPENAI_BASE=${OPENAI_BASE:-}                          # 推理端点，如 http://192.0.2.10:8000/v1
OPENAI_MODEL=${OPENAI_MODEL:-}                        # 模型名
OPENAI_KEY=${OPENAI_KEY:-dummy}                       # 端点 API Key（本地 llama-server 可用 dummy）
PIP_INDEX=${PIP_INDEX:-https://mirrors.aliyun.com/pypi/simple/}
DOCKER_MIRROR=${DOCKER_MIRROR:-docker.1ms.run}        # 国内镜像加速；直连可用则传 "DISABLED"
NODE_MIRROR=${NODE_MIRROR:-https://npmmirror.com/mirrors/node}   # Node.js 20 tarball 镜像
WITH_OBS=${WITH_OBS:-1}                               # 观测栈 Prometheus/Grafana/Langfuse
WITH_MOCK=${WITH_MOCK:-1}                             # mock 推理服务 :9301
WITH_LOCUST=${WITH_LOCUST:-1}                         # Locust 压测台 :8089
WITH_SBX_IMAGE=${WITH_SBX_IMAGE:-1}                   # 自动构建沙箱镜像
BGE_MD5="c6b34e45617a615d177723986a7c12f7"            # bge-small-zh-v1.5 q8_0 gguf
LLAMA_BIN="llama-server-cpu-v0.3.0"                   # 嵌入用 llama.cpp server（offline/ 已打包）
NODE_DIR=/opt/node20
PY=python3.11

say(){ echo -e "\n\033[1;32m==> $*\033[0m"; }
warn(){ echo -e "\033[1;33m[!]\033[0m $*"; }

# ============ Stage 0: 交互补全（向导调用时 env 已带全，跳过） ============
[ -n "$PG_PASSWORD" ] || read -rp "设置 PostgreSQL 密码 [change_me_pg_password]: " PG_PASSWORD
PG_PASSWORD=${PG_PASSWORD:-change_me_pg_password}
[ -n "$OPENAI_BASE" ] || read -rp "推理端点 OpenAI BASE（如 http://192.0.2.10:8000/v1）: " OPENAI_BASE
[ -n "$OPENAI_MODEL" ] || read -rp "模型名（如 example-model-27b）: " OPENAI_MODEL

# ============ Stage 1: 环境检查 ============
say "Stage 1/10 环境检查"
command -v $PY >/dev/null || { warn "缺少 $PY（Ubuntu: apt install python3.11 python3.11-venv）"; exit 1; }
command -v docker >/dev/null || { warn "缺少 docker"; exit 1; }
docker compose version >/dev/null 2>&1 || { warn "缺少 docker compose 插件"; exit 1; }
$($PY -c 'import sys; assert sys.version_info[:2]==(3,11)') || { warn "需要 Python 3.11.x"; exit 1; }

# ============ Stage 2: 仓库落位（保持生产布局） ============
say "Stage 2/10 仓库落位 → $INSTALL_DIR"
mkdir -p "$INSTALL_DIR"
rsync -a --exclude '.git' "$REPO_DIR/" "$INSTALL_DIR/"
cd "$INSTALL_DIR"
if [ "$INSTALL_DIR" != "/opt/agentstack" ]; then
  sed -i "s#/opt/agentstack#$INSTALL_DIR#g" \
    portal/portal_server.py portal/settings_api.py portal/deploy_api.py \
    orchestrator/app/main.py orchestrator/app/mcp_config.json \
    deploy/systemd/*.service mcpbridge/*.service 2>/dev/null || true
  warn "INSTALL_DIR 非默认值，已 sed 代码内路径；如遇遗漏路径请反馈"
fi

# ============ Stage 3: 组件内 venv（与 systemd 单元/代码路径一致） ============
say "Stage 3/10 组件 venv + 冻结依赖（可能需要 5-15 分钟）"
mkvenv(){  # $1=组件名 $2=requirements
  [ -f "$1/venv/bin/pip" ] || $PY -m venv "$1/venv"
  "$1/venv/bin/pip" install -q -r "deploy/requirements/$2" -i "$PIP_INDEX"
  say "  $1/venv 完成（$2）"
}
apt-get install -y -q libgomp1 libatomic1 >/dev/null 2>&1 || true   # llama.cpp / prisma 引擎依赖
mkvenv litellm      litellm.txt
# prisma client 生成（pip 装的 litellm 不带生成物；首次需联网下载引擎）
say "  prisma generate（litellm DB client）"
ln -sf "$INSTALL_DIR/litellm/venv/bin/prisma" /usr/local/bin/prisma
ln -sf "$INSTALL_DIR/litellm/venv/bin/prisma-client-py" /usr/local/bin/prisma-client-py
SCHEMA=$(find litellm/venv -name schema.prisma -path "*litellm*" | head -1)
litellm/venv/bin/prisma generate --schema="$SCHEMA" 2>&1 | tail -1 \
  || warn "prisma generate 失败——litellm 将无法启动，见 THIRD-PARTY.md"
mkvenv orchestrator orchestrator.txt
mkvenv knowledge    knowledge.txt
mkvenv sshmcp       sshmcp.txt
# 自研包 mcp_ssh_session v0.2.7 拷入 sshmcp venv site-packages（纯 Python，勿 pip 安装）
SITE=$(sshmcp/venv/bin/python -c "import sysconfig; print(sysconfig.get_paths()['purelib'])")
mkdir -p "$SITE"; rm -rf "$SITE/mcp_ssh_session"
cp -r sshmcp/mcp_ssh_session "$SITE/"
# v4.1：审计旁路库同样拷进 venv。sshmcp 由 mcp-ssh 入口启动，sys.path 里
# 只有 site-packages，找不到 /opt/agentstack/auditlib；两处必须是同一份源码。
rm -rf "$SITE/auditlib"; cp -r auditlib "$SITE/"
mkvenv sandbox       sandbox.txt            # 沙箱 Runner（docker SDK + fastapi）
mkvenv locust        locust.txt             # 压测台（独立 venv，gevent 与主链路隔离）

# ============ Stage 4: PG(pgvector) + 建库导表 ============
say "Stage 4/10 PostgreSQL (pgvector:pg16)"
PULL(){ docker pull "$1" 2>/dev/null || { [ "$DOCKER_MIRROR" != "DISABLED" ] && docker pull "$DOCKER_MIRROR/$1" && docker tag "$DOCKER_MIRROR/$1" "$1" && docker rmi "$DOCKER_MIRROR/$1"; }; }
docker ps -a --format '{{.Names}}' | grep -qx agent-pg || {
  PULL pgvector/pgvector:pg16
  docker run -d --name agent-pg --restart unless-stopped \
    -e POSTGRES_USER=agent -e POSTGRES_PASSWORD="$PG_PASSWORD" -e POSTGRES_DB=agentdb \
    -p 5432:5432 pgvector/pgvector:pg16
  sleep 6
}
docker start agent-pg >/dev/null 2>&1 || true
for DB in agentdb kbdb litellm agentdb_main agentdb_rag langfuse; do
  docker exec agent-pg psql -U agent -lqt | cut -d'|' -f1 | grep -qw "$DB" || \
    docker exec agent-pg createdb -U agent "$DB"
done
say "  导入表结构（schema-only，无数据）"
for DB in agentdb kbdb litellm agentdb_main agentdb_rag langfuse; do
  docker exec -i agent-pg psql -U agent -d "$DB" -q < "deploy/sql/$DB-schema.sql" || warn "$DB 导表告警（可重复执行）"
done
# 默认推理端点入库（Portal「模型接入」真源；用户输入渲染，登录后可在 Portal 修改）
docker exec agent-pg psql -U agent -d agentdb -q -c \
  "DELETE FROM model_endpoints WHERE is_default;
   INSERT INTO model_endpoints (name, provider, model, api_base, api_key, is_default, enabled, note)
   VALUES ('default', 'openai', '$OPENAI_MODEL', '$OPENAI_BASE', '$OPENAI_KEY', true, true, '安装向导写入');" \
  && say "  默认推理端点已入库（$OPENAI_BASE · $OPENAI_MODEL）" \
  || warn "默认端点入库失败——请在 Portal「系统配置→模型接入」手工添加"
# 技能种子（29 项自研技能，含预计算 embedding，512 维对齐 bge-small；幂等）
[ -f deploy/sql/skills-seed.sql ] && \
  docker exec -i agent-pg psql -U agent -d agentdb -q < deploy/sql/skills-seed.sql \
  && say "  技能种子已导入" || warn "技能种子导入失败（技能检索将不可用）"
# v4.1：登记 schema 版本台账（存量结构 = 0001 baseline）。
# 全量 dump 建出来的库没有版本行，不登记的话后续增量迁移无法判断起点；
# 重复执行是幂等的（已有台账直接跳过），所以每次安装都跑。
PG_PASSWORD="$PG_PASSWORD" python3 -m engine.migrate baseline --at 0001 \
  || warn "schema 台账登记失败（后续 migrate apply 会被拒绝，请手工排查）"
# v4.1：把 0002 之后的结构（审计表 ops_audit / config_change）建出来。
# baseline 只登记"现状是 0001"，不会执行任何 DDL；真正的增量必须走 apply。
# 没有这两张表，审计汇聚器每 30s 报一次"表不存在"。
PG_PASSWORD="$PG_PASSWORD" python3 -m engine.migrate apply || warn "增量迁移失败（审计/配置台账不可用）：agentstack-ctl migrate status 查看"
# v4.1：agentstack-ctl 统一入口（子命令按版本挂入：migrate / audit / health / rotate / config / secret-scan）
cat > /usr/local/bin/agentstack-ctl <<'CTL'
#!/bin/sh
# AgentStackDyno 运维 CLI（v4.1）
HOME_DIR="${AGENTSTACK_HOME:-/opt/agentstack}"
cd "$HOME_DIR" || exit 78
cmd="${1:-help}"
[ $# -gt 0 ] && shift
case "$cmd" in
  migrate) exec python3 -m engine.migrate "$@" ;;
  audit)   exec python3 -m auditlib.shipper "$@" ;;
  health)  exec python3 -m engine.ops health "$@" ;;
  rotate)  exec python3 -m engine.rotate "$@" ;;
  config)  exec python3 -m engine.ops config "$@" ;;
  secret-scan) exec python3 -m engine.ops secret-scan "$@" ;;
  egress)  exec python3 -m engine.ops egress "$@" ;;
  help|-h|--help) ;;
  *) echo "用法: agentstack-ctl {migrate|audit|health|rotate|config|secret-scan|egress} ..." >&2; exit 2 ;;
esac
echo "用法: agentstack-ctl {migrate|audit|health|rotate|config|secret-scan|egress} ..."
exit 0
CTL
chmod +x /usr/local/bin/agentstack-ctl

# v4.3：pg MCP 的只读 DSN 迁到独立 EnvironmentFile（0600），不再写进 mcp_config.json 的 args
# （mcp_config 现在只记服务名；凭据不进 unit 文件、不进代码仓）
# 口令策略：优先 PG_RO_PASSWORD 环境变量 > 既有 mcp-services.env 复用 > 现场随机生成
# （仓库与部署载荷内不存任何口令，基线扫描零命中）
MCP_ENVF=/etc/agentstack/mcp-services.env
install -d -m 0750 /etc/agentstack
RO_PW=""
if [ -n "${PG_RO_PASSWORD:-}" ]; then
  RO_PW="$PG_RO_PASSWORD"
elif [ -f "$MCP_ENVF" ]; then
  RO_PW=$(sed -n 's/^PG_RO_PASSWORD=//p' "$MCP_ENVF" | head -1)
fi
if [ -z "$RO_PW" ]; then
  RO_PW=$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | cut -c1-20)
  say "  已生成 agent_ro 随机口令（仅落 $MCP_ENVF，0600）"
fi
if ! docker exec agent-pg psql -U agent -d agentdb -tAc "SELECT 1 FROM pg_roles WHERE rolname='agent_ro'" 2>/dev/null | grep -qx 1; then
  docker exec agent-pg psql -U agent -d postgres -qc "CREATE ROLE agent_ro WITH LOGIN PASSWORD '$RO_PW'" \
    && say "  已创建只读角色 agent_ro" || warn "agent_ro 创建失败（pg MCP 将降级，编排器日志可见）"
else
  docker exec agent-pg psql -U agent -d postgres -qc "ALTER ROLE agent_ro WITH LOGIN PASSWORD '$RO_PW'" \
    >/dev/null 2>&1 || warn "agent_ro 口令同步失败（沿用旧口令，如 mcp-services.env 未变可忽略）"
fi
docker exec agent-pg psql -U agent -d agentdb -qc \
  "GRANT CONNECT ON DATABASE agentdb TO agent_ro;
   GRANT USAGE ON SCHEMA public TO agent_ro;
   GRANT SELECT ON ALL TABLES IN SCHEMA public TO agent_ro;
   GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO agent_ro;" >/dev/null 2>&1 || true
umask 077
{
  printf 'PG_RO_PASSWORD=%s\n' "$RO_PW"
  printf 'PG_MCP_DSN=postgresql://agent_ro:%s@127.0.0.1:5432/agentdb\n' "$RO_PW"
} > "$MCP_ENVF"
chmod 600 "$MCP_ENVF"
umask 022

# ============ Stage 5: 配置渲染（.env / config.yaml / conf / 观测栈 env） ============
say "Stage 5/10 渲染配置"
MASTER_KEY="sk-$(head -c 24 /dev/urandom | sha256sum | cut -c1-40)"
UI_PASSWORD="UI-$(head -c 12 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9')"
INTERNAL_TOKEN="$(head -c 24 /dev/urandom | sha256sum | cut -c1-48)"
GF_ADMIN_PASSWORD="$(head -c 18 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9')"
LF_USER_PASSWORD="$(head -c 12 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9')"
mkdir -p /etc/agentstack logs workspace
sed -e "s/<PG_PASSWORD>/$PG_PASSWORD/g" \
    -e "s/<ADMIN_PASSWORD>/$UI_PASSWORD/g" \
    -e "s|<OPENAI_KEY>|$OPENAI_KEY|g" \
    -e "s/<INTERNAL_TOKEN>/$INTERNAL_TOKEN/g" \
    -e "s/<REGISTRY_PASSWORD>/$(head -c 18 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9')/g" \
    -e "s/<PROJECT_PUBLIC_KEY>/$(head -c 8 /dev/urandom | sha256sum | cut -c1-12)/g" \
    deploy/conf/agentstack.conf.example > /etc/agentstack/agentstack.conf

# v4.1：两阶段灰度（设计 12.1）。发布包默认 B（强制期，A 级缺失拒启）。
# 检测到存量环境（已有编排器 venv 或 agentdb 数据）时，自动降级到 A（观测期）：
#   A 级缺失只告警不拒启，SSH 策略降为 audit，出口模式保持 open——
#   避免"升级第一天就把原本能跑的现场升成起不来"。
# 观测一个使用周期（无误杀、无误报）后，人工切回 B：agentstack-ctl config set security rollout_phase B
if [ -d /opt/agentstack/orchestrator/venv ] || [ -d /opt/agentstack/datastore/pgdata ]; then
  echo "  [灰度] 检测到存量环境，rollout_phase 降为 A（观测期）；确认无误杀后切回 B"
  sed -i -e 's/^rollout_phase = B/rollout_phase = A/' \
         -e 's/^ssh_policy = enforce/ssh_policy = audit/' \
         -e 's/^mode = open$/mode = open/' \
         /etc/agentstack/agentstack.conf
fi

# litellm 网关配置（WorkingDirectory=$INSTALL_DIR/litellm，单元引用相对路径 config.yaml）
sed -e "s|openai/your-model-name|openai/$OPENAI_MODEL|" \
    -e "s|http://127.0.0.1:8000/v1|$OPENAI_BASE|" \
    release/conf/litellm-config.yaml > litellm/config.yaml

# v4.1：网关凭据落独立 env 文件（0600），不再写死在 .service 的 Environment=
# 里（systemd 会把它明文回显在 systemctl show，且随部署载荷扩散、无法轮转）
# 唯一落点 /etc/agentstack/litellm.env（0600），由 gen_litellm_env.py 生成；
# 它与 agentstack.conf [litellm] ui_password 同值（Portal 的 /lt-autologin 读后者），
# 两条部署路径（本脚本 / engine 的 gateway 组件）共用同一份生成逻辑。
mkdir -p /etc/agentstack
python3 release/gen_litellm_env.py \
    --db-url "postgresql://agent:$PG_PASSWORD@127.0.0.1:5432/litellm" \
    --master-key "$MASTER_KEY" --ui-username admin \
  || warn "litellm.env 生成失败——网关将无法启动（检查 python3 与 release/gen_litellm_env.py）"
say "  网关凭据 -> /etc/agentstack/litellm.env (0600)"

# 编排器环境（main.py 启动时 load_dotenv 加载）
# v4.1 env 保护：存量升级时 orchestrator/.env 承载现役真实配置（网段、MAX_TOOL_ROUNDS 等），
# 盲渲染会把模板占位值/旧网段盖上去。改为：已有 .env 则保留现值、仅追加模板中缺失的键。
_r_env="$(mktemp)"
sed -e "s|sk-change_me|$MASTER_KEY|" \
    -e "s/change_me_pg_password/$PG_PASSWORD/g" \
    -e "s/change_me_internal_token/$INTERNAL_TOKEN/g" \
    release/conf/orchestrator.env > "$_r_env"
if [ -s orchestrator/.env ]; then
  warn "检测到既有 orchestrator/.env —— 保留现值，仅追加缺失键（v4.1 保护）"
  while IFS= read -r _line; do
    case "$_line" in ''|\#*) continue ;; esac
    _k="${_line%%=*}"
    [ -n "$_k" ] || continue
    if ! grep -qE "^${_k}=" orchestrator/.env; then
      printf '%s\n' "$_line" >> orchestrator/.env
      say "  追加缺失键: $_k"
    fi
  done < "$_r_env"
  rm -f "$_r_env"
else
  mv "$_r_env" orchestrator/.env
  chmod 600 orchestrator/.env
fi

# 观测栈 env（Grafana 管理口令 + Langfuse 全套，随机生成；详见收尾凭据输出）
if [ "$WITH_OBS" = "1" ]; then
  LFSALT="$(openssl rand -hex 32)"; LFENC="$(openssl rand -hex 32)"; LFSECRET="$(openssl rand -hex 32)"
  LFCHPWD="$(head -c 12 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9')"
  LFMINIO="$(head -c 12 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9')"
  LFREDIS="$(head -c 12 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9')"
  LFPK="pk-lf-$(head -c 8 /dev/urandom | sha256sum | cut -c1-16)"
  LFSK="sk-lf-$(head -c 16 /dev/urandom | sha256sum | cut -c1-32)"
  cat > langfuse/.env <<EOF
NEXTAUTH_URL=http://127.0.0.1:13000
NEXTAUTH_SECRET=$LFSECRET
SALT=$LFSALT
ENCRYPTION_KEY=$LFENC
TELEMETRY_ENABLED=false
DATABASE_URL=postgresql://postgres:change_me_langfuse_pg@postgres:5432/postgres
CLICKHOUSE_USER=clickhouse_a
CLICKHOUSE_PASSWORD=$LFCHPWD
MINIO_ROOT_USER=minio_root
MINIO_ROOT_PASSWORD=$LFMINIO
REDIS_AUTH=$LFREDIS
LANGFUSE_INIT_ORG_ID=org_local
LANGFUSE_INIT_ORG_NAME=本地组织
LANGFUSE_INIT_PROJECT_ID=prj_local
LANGFUSE_INIT_PROJECT_NAME=本地项目
LANGFUSE_INIT_PROJECT_PUBLIC_KEY=$LFPK
LANGFUSE_INIT_PROJECT_SECRET_KEY=$LFSK
LANGFUSE_INIT_USER_EMAIL=admin@local.dev
LANGFUSE_INIT_USER_NAME=admin
LANGFUSE_INIT_USER_PASSWORD=$LF_USER_PASSWORD
EOF
  printf 'GF_ADMIN_PASSWORD=%s\n' "$GF_ADMIN_PASSWORD" > prometheus/.env
  chmod 600 prometheus/.env
  # 存量环境：grafana.db 里存着上一次的口令，env 只对新库生效；容器在跑就同步重置
  if docker ps --format '{{.Names}}' | grep -qx grafana; then
    docker exec grafana grafana cli admin reset-admin-password "$GF_ADMIN_PASSWORD" >/dev/null 2>&1 \
      || echo '  [warn] Grafana 管理口令重置失败（docker exec grafana grafana cli admin reset-admin-password <新口令>）' >&2
  fi
fi

# ============ Stage 6: Node.js 20 + MCP server（编排器外部工具） ============
say "Stage 6/10 Node.js 20 + MCP servers"
if [ -x "$NODE_DIR/bin/mcp-server-filesystem" ]; then
  say "  $NODE_DIR 已就绪，跳过"
else
  if command -v node >/dev/null && [ "$(node -v 2>/dev/null | cut -c2-3)" = "20" ]; then
    say "  系统已有 Node 20，npm 全局安装 MCP servers"
    npm i -g --registry=https://registry.npmmirror.com @modelcontextprotocol/server-filesystem@2026.8.31 @modelcontextprotocol/server-postgres@0.6.2
    warn "npm 全局 bin 路径 $(dirname $(command -v node)) 需与 orchestrator/app/mcp_config.json 中 command 路径一致，必要时手工调整"
  else
    say "  下载 Node 20 tarball → $NODE_DIR（来源 $NODE_MIRROR）"
    NV=$(curl -fsSL "$NODE_MIRROR/" 2>/dev/null | grep -oE 'v20\.[0-9]+\.[0-9]+' | sort -Vu | tail -1 || true)
    NV=${NV:-v20.19.0}
    curl -fsSL "$NODE_MIRROR/$NV/node-$NV-linux-x64.tar.xz" -o /tmp/node20.tar.xz \
      && mkdir -p "$NODE_DIR" \
      && tar -xJf /tmp/node20.tar.xz -C "$NODE_DIR" --strip-components=1 \
      && env PATH="$NODE_DIR/bin:$PATH" "$NODE_DIR/bin/npm" i -g --registry=https://registry.npmmirror.com @modelcontextprotocol/server-filesystem@2026.8.31 @modelcontextprotocol/server-postgres@0.6.2 \
      || warn "Node/MCP 安装失败——编排器仅有内置工具，可稍后手工补装（THIRD-PARTY.md「运行时二进制」）"
  # node 进系统 PATH（MCP npm 包 shim 首行是 #!/usr/bin/env node，systemd 环境依赖它）
  ln -sf "$NODE_DIR/bin/node" /usr/local/bin/node
  fi
fi

# ============ Stage 7: llama-server（嵌入）就位 ============
say "Stage 7/10 嵌入服务检查"
if [ -x "$INSTALL_DIR/$LLAMA_BIN" ]; then
  chmod +x "$INSTALL_DIR/$LLAMA_BIN"; LLAMA_OK=1
elif [ -f "$REPO_DIR/offline/$LLAMA_BIN" ]; then
  install -m 755 "$REPO_DIR/offline/$LLAMA_BIN" "$INSTALL_DIR/$LLAMA_BIN"; LLAMA_OK=1
  say "已从 offline/ 就位 $LLAMA_BIN"
else
  warn "缺少 $INSTALL_DIR/$LLAMA_BIN（llama.cpp 0.3.0-dev CPU build，offline/ 中亦无）"
  warn "知识库/技能检索将不可用，其余功能不受影响；获取方式见 THIRD-PARTY.md「运行时二进制」"
  LLAMA_OK=0
fi
if [ ! -f models/bge-small-zh-v1.5-q8_0.gguf ] && [ -f "$REPO_DIR/offline/bge-small-zh-v1.5-q8_0.gguf" ]; then
  mkdir -p models && cp "$REPO_DIR/offline/bge-small-zh-v1.5-q8_0.gguf" models/
  say "已从 offline/ 就位嵌入模型"
fi
[ -f models/bge-small-zh-v1.5-q8_0.gguf ] && md5sum -c <<<"$BGE_MD5  models/bge-small-zh-v1.5-q8_0.gguf" \
  || warn "嵌入模型未就位（offline/ 缺失时见 THIRD-PARTY.md「运行时二进制」）"

# ============ Stage 8: Redis + 沙箱镜像 + systemd 服务 ============
say "Stage 8/10 Redis / 沙箱镜像 / systemd 服务"
command -v redis-server >/dev/null || apt-get install -y -q redis-server >/dev/null 2>&1 || warn "redis-server 安装失败（Ubuntu: apt install redis-server）"
systemctl enable --now redis-server >/dev/null 2>&1 || true

if [ "$WITH_SBX_IMAGE" = "1" ]; then
  docker images --format '{{.Repository}}:{{.Tag}}' | grep -qx 'agent-sandbox:py311-v25' || {
    say "  构建沙箱镜像 agent-sandbox:py311-v25（基础层走镜像加速）"
    PULL python:3.11-slim
    docker build -t agent-sandbox:py311-v25 sandbox/ || warn "沙箱镜像构建失败——沙箱类任务不可用，可稍后重试"
  }
  # 共享常驻沙箱容器 sandbox-1（旧语义兼容路径；per-user 池容器按需创建）
  docker ps -a --format '{{.Names}}' | grep -qx sandbox-1 || \
    docker run -d --name sandbox-1 --restart unless-stopped \
      -v "$INSTALL_DIR/workspace:/workspace" -w /workspace --user sandbox \
      --cap-drop ALL --security-opt no-new-privileges:true \
      --cpus 2 --memory 2g --pids-limit 256 \
      agent-sandbox:py311-v25 sleep infinity >/dev/null 2>&1 || true
else
  warn "已跳过沙箱镜像构建（WITH_SBX_IMAGE=0）；沙箱类任务将不可用"
fi

# v4.1：单元文件不再承载任何凭据，只需替换安装前缀
for u in deploy/systemd/agent-*.service deploy/systemd/agent-*.timer; do
  [ -e "$u" ] || continue
  sed -e "s#/opt/agentstack#$INSTALL_DIR#g" \
    "$u" > /etc/systemd/system/$(basename "$u")
done
# v4.3：MCP 四件套单元随 mcpbridge 组件目录发布（stdio→streamable-http 服务化）
for u in mcpbridge/agent-mcp-*.service; do
  [ -e "$u" ] || continue
  sed -e "s#/opt/agentstack#$INSTALL_DIR#g" \
    "$u" > /etc/systemd/system/$(basename "$u")
done
# v4.1：审计 spool 目录（sshmcp 以 root 追加写；目录 0750 防止普通用户翻看命令历史）
install -d -m 0750 /var/log/agentstack/audit
# v4.1：主密钥已随 gen_litellm_env.py 写入 litellm.env，不再用 drop-in 追加
# （两份来源迟早不一致）。drop-in 只保留 prisma 需要的 HOME。
mkdir -p /etc/systemd/system/agent-litellm.service.d
cat > /etc/systemd/system/agent-litellm.service.d/local.conf <<EOF
[Service]
Environment=HOME=/root
EOF
systemctl daemon-reload
for s in agent-litellm agent-orchestrator agent-portal agent-sandbox agent-wizard \
         agent-mcp-fs agent-mcp-pg agent-mcp-fetch agent-mcp-ssh; do
  systemctl enable --now "$s" >/dev/null 2>&1 || warn "$s 启动失败，journalctl -u $s -n 50 查看"
done
if [ "$LLAMA_OK" = "1" ]; then
  systemctl enable --now agent-embedding >/dev/null 2>&1 || warn "agent-embedding 启动失败"
else
  warn "agent-embedding 未启动（$LLAMA_BIN 未就位）；就位后: systemctl enable --now agent-embedding"
fi
if [ "$WITH_MOCK" = "1" ]; then
  systemctl enable --now agent-mock >/dev/null 2>&1 || warn "agent-mock 启动失败"
fi
if [ "$WITH_LOCUST" = "1" ]; then
  systemctl enable --now agent-locust >/dev/null 2>&1 || warn "agent-locust 启动失败"
fi
# v4.1：审计汇聚 timer（30s 一次；首次在开机 60s 后，给 PG 和迁移留时间）
systemctl enable --now agent-audit-shipper.timer >/dev/null 2>&1 \
  || warn "审计汇聚 timer 启动失败（审计仍写本地 spool，不影响业务）；systemctl status agent-audit-shipper.timer 查看"

# ============ Stage 9: 观测栈（node_exporter + Prometheus/Grafana + Langfuse） ============
if [ "$WITH_OBS" = "1" ]; then
  say "Stage 9/10 观测栈（Prometheus/Grafana + Langfuse）"
  command -v node_exporter >/dev/null || apt-get install -y -q prometheus-node-exporter >/dev/null 2>&1 || warn "node_exporter 安装失败（apt install prometheus-node-exporter）"
  systemctl enable --now prometheus-node-exporter >/dev/null 2>&1 || true
  say "  预拉取观测栈镜像（经 $DOCKER_MIRROR）"
  for img in prom/prometheus:latest grafana/grafana:11.1.0 \
             langfuse/langfuse:4 langfuse/langfuse-worker:4 \
             clickhouse/clickhouse-server:25.12 minio/minio:latest redis:7.4 postgres:17; do
    PULL "$img" || warn "镜像 $img 拉取失败（compose up 时会重试官方源）"
  done
  # minio:latest 部分国内镜像源缺货，多源兜底
  docker images --format '{{.Repository}}:{{.Tag}}' | grep -qx 'minio/minio:latest' || {
    for img in swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/minio/minio:latest \
               dockerpull.org/minio/minio:latest minio/minio:latest; do
      timeout 150 docker pull "$img" >/dev/null 2>&1 && \
        { [ "$img" != "minio/minio:latest" ] && docker tag "$img" minio/minio:latest; break; }
    done
  }
  (cd prometheus && docker compose up -d) || warn "Prometheus/Grafana 启动失败"
  (cd langfuse && docker compose up -d) || warn "Langfuse 栈启动失败（含 ClickHouse/MinIO，首次启动需 1-2 分钟就绪）"
else
  say "Stage 9/10 观测栈已跳过（WITH_OBS=0）；Portal 中 Langfuse/Grafana/Prometheus 显示离线属预期"
fi

# ============ Stage 10: 集群台账（cluster.json） + 收尾 ============
say "Stage 10/10 集群台账"
LLM_HOST=$(echo "$OPENAI_BASE" | sed -E 's#https?://##; s#/v1/?$##; s#/$##')
cat > /etc/agentstack/cluster.json <<JSON
{
  "prom": "http://127.0.0.1:9090",
  "grafana_origin": "http://127.0.0.1:3300",
  "langfuse": "http://127.0.0.1:13000",
  "locust": "http://127.0.0.1:8089",
  "llm_host": "$LLM_HOST",
  "nodes": [
    { "name": "node-orch", "ip": "127.0.0.1", "role": "orch" },
    { "name": "node-data", "ip": "127.0.0.1", "role": "data" },
    { "name": "node-sbx",  "ip": "127.0.0.1", "role": "sandbox" },
    { "name": "node-obs",  "ip": "127.0.0.1", "role": "obs" }
  ]
}
JSON
say "完成。生成的凭据（请妥善保管）："
echo "  litellm 网关主密钥 MASTER_KEY : $MASTER_KEY   （已注入 agent-litellm 与 orchestrator/.env）"
echo "  litellm UI 登录               : admin / $UI_PASSWORD"
echo "  internal_token                : $INTERNAL_TOKEN"
if [ "$WITH_OBS" = "1" ]; then
  echo "  Grafana 管理员                : admin / $GF_ADMIN_PASSWORD"
  echo "  Langfuse 登录                 : admin@local.dev / $LF_USER_PASSWORD"
fi
echo ""
echo "接下来："
echo "  1) 打开 http://127.0.0.1:8200 → 系统配置 → 模型接入 → 核对端点($OPENAI_BASE) → 应用生效"
echo "  2) Portal 管理员登录：admin / 首启自动生成（见 $INSTALL_DIR/logs/admin_bootstrap.txt），登录后请立即修改"
echo "  3) 知识库语料：默认空库，KB 类测试题需先在 Portal 上传语料"
echo "  4) 测试中心 → loopback 套件 → 跑测验证链路（沙箱/运维类题依赖沙箱 Runner :8100，已随脚本拉起）"
echo "  口令：编排器一律用别名 agent-main 调网关，换模型只需在 Portal 操作，零改代码。"
