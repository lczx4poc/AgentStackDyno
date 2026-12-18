-- +migration:dbs agentdb
-- 0003_ops_audit —— 执行审计 + 配置变更台账（v4.1）
--
-- 两张表放同一个迁移：它们是同一条"谁在什么时候改了什么"的证据链。
-- 分开迁移会让后续版本（4.2 评测、4.4 队列）没有统一的时间基准可对齐。
--
-- 与设计文档 10.1 的差异（编码时确定，均已验证）：
--   1. 增列 event_id / event_sha / node。设计文档要求"按 (ts, sha256) 幂等"，
--      但 sha 不存进表里就无法建唯一约束，重投只能靠应用层判断——那已经把
--      重复数据写进去了。event_sha 是 spool 整行的 sha256，冲突即跳过。
--   2. ts 由写入端给（spool 里的事件发生时间），不用 DEFAULT now()。
--      汇聚有 30s 延迟；用 now() 会让"命令几点执行的"整体偏移，
--      跨节点时更乱（各节点时钟 vs 数据库时钟）。
--   3. 不加 decision 的 CHECK 约束。新通道（egress/sandbox）可能需要新的
--      取值，加约束就得为加一个词再发一次迁移；数据质量用索引和查询保证。
--
-- 幂等：全部 IF NOT EXISTS。0003 之后不再改本文件（改了 migrate verify 会报
-- 校验和漂移），后续结构变化一律新开 0004。

CREATE TABLE IF NOT EXISTS public.ops_audit (
  id          bigserial    PRIMARY KEY,
  ts          timestamptz  NOT NULL,
  actor       text         NOT NULL,
  channel     text         NOT NULL,
  target      text,
  action      text         NOT NULL,
  decision    text         NOT NULL,
  reason      text,
  payload     jsonb        NOT NULL DEFAULT '{}'::jsonb,
  trace_id    text,
  event_id    text,
  event_sha   char(64)     NOT NULL,
  node        text
);

COMMENT ON TABLE  public.ops_audit IS '执行审计（v4.1）：ssh / sandbox / api / cli / wizard / egress 全通道';
COMMENT ON COLUMN public.ops_audit.ts        IS '事件发生时间（写入端时钟），非入库时间';
COMMENT ON COLUMN public.ops_audit.actor     IS '编排器注入的用户身份（ContextVar），不是模型传入的 username';
COMMENT ON COLUMN public.ops_audit.channel   IS 'ssh | sandbox | api | cli | wizard | egress';
COMMENT ON COLUMN public.ops_audit.action    IS 'exec | rotate | config_change | read | write | block';
COMMENT ON COLUMN public.ops_audit.decision  IS 'allow | block | error';
COMMENT ON COLUMN public.ops_audit.payload   IS '通道自定义字段；cmd 截断 2000 字符并附 cmd_sha256，敏感键已脱敏';
COMMENT ON COLUMN public.ops_audit.event_sha IS 'spool 整行 sha256；与 ts 组成唯一键，保证重复投递幂等';
COMMENT ON COLUMN public.ops_audit.node      IS '产生该事件的节点 hostname（多机汇聚到同一张表）';

-- 汇聚幂等键：同一行重复投递 → ON CONFLICT DO NOTHING
CREATE UNIQUE INDEX IF NOT EXISTS uq_ops_audit_event
  ON public.ops_audit (ts, event_sha);

CREATE INDEX IF NOT EXISTS idx_ops_audit_ts
  ON public.ops_audit (ts DESC);
CREATE INDEX IF NOT EXISTS idx_ops_audit_actor
  ON public.ops_audit (actor, ts DESC);
-- 被拦截的动作是最高频的查询（安全巡检），单独建部分索引
CREATE INDEX IF NOT EXISTS idx_ops_audit_blocked
  ON public.ops_audit (decision, ts DESC) WHERE decision = 'block';

CREATE TABLE IF NOT EXISTS public.config_change (
  id          bigserial    PRIMARY KEY,
  ts          timestamptz  NOT NULL DEFAULT now(),
  scope       text         NOT NULL,
  key         text         NOT NULL,
  old_masked  text,
  new_masked  text,
  actor       text         NOT NULL,
  source      text         NOT NULL,
  result      text         NOT NULL
);

COMMENT ON TABLE  public.config_change IS '配置/凭据变更台账（v4.1）：scope 为 conf 段 / env 文件 / 契约名';
COMMENT ON COLUMN public.config_change.old_masked IS '脱敏值，复用 portal/settings_api.mask_key 的规则';
COMMENT ON COLUMN public.config_change.source     IS 'portal | cli | wizard | rotate';
COMMENT ON COLUMN public.config_change.result     IS 'applied | failed | rolled_back';

CREATE INDEX IF NOT EXISTS idx_cfg_change_ts
  ON public.config_change (ts DESC);
CREATE INDEX IF NOT EXISTS idx_cfg_change_key
  ON public.config_change (scope, key, ts DESC);
