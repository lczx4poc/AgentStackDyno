-- +migration:dbs agentdb,kbdb,agentdb_main,agentdb_rag
-- 0002_schema_version —— 版本台账的索引与注释补齐
--
-- 表本身由迁移执行器用 CREATE TABLE IF NOT EXISTS 自举（鸡生蛋：台账表不能
-- 靠迁移文件来建）。本文件只补"自举路径给不了"的东西：查询索引与说明。
-- 幂等：重复执行不报错，首次安装与已有安装结果一致。

CREATE INDEX IF NOT EXISTS idx_schema_version_applied_at
  ON public.schema_version (db_name, applied_at DESC);

COMMENT ON COLUMN public.schema_version.checksum IS
  '迁移文件 sha256；与部署载荷不一致即判定文件被改动，apply 直接中止';

COMMENT ON COLUMN public.schema_version.name IS
  '迁移名；baseline: 前缀表示该行由 migrate baseline 补登，不是真实执行';

COMMENT ON TABLE public.schema_meta IS
  'v4.1 结构指纹：baseline/apply 后写入，verify 时比对，用于发现手工改表';
