-- 0004_service_registry.sql
-- v4.3：MCP 服务化（streamable-http）的注册中心。
--
-- 背景：v4.3 起 kb / fs / pg / fetch / ssh 五个 MCP server 由「编排器进程树里的
-- stdio 子进程」改为「独立 systemd 服务 + HTTP 端点」。编排器不再写死 URL，
-- 而是按「能力（工具名）」到本表寻址；服务启动时自注册，运行期按 ttl 心跳，
-- 超时即视为不可用（编排器侧还有 fallback.url 兜底与单 server 失败隔离）。
--
-- 幂等：engine.registry 启动时也会执行同一份 DDL（IF NOT EXISTS），
-- 因此本迁移既用于新装，也用于既有环境补登记。

CREATE TABLE IF NOT EXISTS public.service_registry (
  service      text        NOT NULL,
  node         text        NOT NULL,
  endpoint     text        NOT NULL DEFAULT '',
  transport    text        NOT NULL DEFAULT 'streamable_http',
  tools        jsonb       NOT NULL DEFAULT '[]'::jsonb,
  version      text        NOT NULL DEFAULT '',
  status       text        NOT NULL DEFAULT 'up',
  heartbeat_at timestamptz NOT NULL DEFAULT now(),
  ttl_sec      integer     NOT NULL DEFAULT 45,
  meta         jsonb       NOT NULL DEFAULT '{}'::jsonb,
  PRIMARY KEY (service, node)
);

COMMENT ON TABLE  public.service_registry IS 'MCP 服务注册中心（v4.3）：能力寻址 + 心跳租约';
COMMENT ON COLUMN public.service_registry.tools      IS '该服务对外暴露的工具名数组，编排器按需筛选';
COMMENT ON COLUMN public.service_registry.endpoint   IS 'streamable-http 端点，如 http://127.0.0.1:9304/mcp';
COMMENT ON COLUMN public.service_registry.heartbeat_at IS '最近一次心跳；超过 ttl_sec 未更新即视为下线';
COMMENT ON COLUMN public.service_registry.ttl_sec    IS '心跳租约秒数，默认 45（桥接进程 15s 一跳）';

CREATE INDEX IF NOT EXISTS idx_service_registry_service
  ON public.service_registry (service);
CREATE INDEX IF NOT EXISTS idx_service_registry_heartbeat
  ON public.service_registry (heartbeat_at DESC);
