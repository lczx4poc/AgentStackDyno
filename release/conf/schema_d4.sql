-- v3.5：系统配置页数据表（模型接入 + 主机凭据），幂等可重复执行
CREATE TABLE IF NOT EXISTS public.model_endpoints (
  id serial PRIMARY KEY,
  name text NOT NULL UNIQUE,
  provider text NOT NULL DEFAULT 'openai',
  model text NOT NULL,
  api_base text NOT NULL,
  api_key text NOT NULL DEFAULT '',
  timeout integer NOT NULL DEFAULT 120,
  is_default boolean NOT NULL DEFAULT false,
  enabled boolean NOT NULL DEFAULT true,
  note text NOT NULL DEFAULT '',
  created_at timestamptz DEFAULT now(),
  updated_at timestamptz DEFAULT now()
);

-- 最多一个默认端点（partial unique index）
CREATE UNIQUE INDEX IF NOT EXISTS model_endpoints_one_default
  ON public.model_endpoints ((is_default)) WHERE is_default;

CREATE TABLE IF NOT EXISTS public.ssh_hosts (
  id serial PRIMARY KEY,
  name text NOT NULL UNIQUE,
  host text NOT NULL,
  port integer NOT NULL DEFAULT 22,
  username text NOT NULL,
  password text NOT NULL DEFAULT '',
  note text NOT NULL DEFAULT '',
  created_at timestamptz DEFAULT now(),
  updated_at timestamptz DEFAULT now()
);
