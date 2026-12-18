#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.3 L4 Skill 层 · 数据层初始化 + 离线检索验证
1) agentdb 建 skills 表（pgvector 512 维）
2) 写入 make-ppt / make-chart / file-report 三个 skill（embedding 由 :8081 bge 实时计算）
3) 离线检索验证：典型 query 的 top-k 相似度，用于定阈值

v4.1：去掉写死的库口令（见 config_guard.PLACEHOLDERS）。连接串按优先级取：
     --dsn 参数  >  环境变量 SKILL_PG_DSN  >  报错退出(78)
既不再"悄悄连一个可能不存在的库"，也不会把旧弱口令带进任何环境。
"""
import argparse
import json
import os
import sys
import urllib.request

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config_guard import cfg, enforce  # noqa: E402

EMB_URL = "http://127.0.0.1:8081/v1/embeddings"
QUERY_INSTR = "为这个句子生成表示以用于检索相关文章："  # bge 官方检索指令前缀（仅 query 侧）

SKILLS = {
    "make-ppt": {
        "description": "用 python-pptx 在沙箱中生成 .pptx 演示文稿。当用户要求做 PPT、生成演示文稿、制作汇报材料、输出幻灯片时使用。",
        "body": """# 制作 PPT

## 步骤
1. 使用 run_python 工具执行 python-pptx 代码（沙箱镜像已预装，无需 pip install）
2. 标题页用 slide_layouts[0]，标题+内容页用 slide_layouts[1]
3. 生成结束后必须保存到 /workspace/<文件名>.pptx（/workspace 已挂载宿主机，用户可直接下载）
4. 保存后用 list_directory 或 run_python 确认文件存在与大小

## 代码模板
```python
from pptx import Presentation
from pptx.util import Pt

prs = Presentation()

# 标题页
s = prs.slides.add_slide(prs.slide_layouts[0])
s.shapes.title.text = "文档主标题"
s.placeholders[1].text = "副标题说明"

# 内容页（多页循环）
for title, lines in pages:
    s = prs.slides.add_slide(prs.slide_layouts[1])
    s.shapes.title.text = title
    tf = s.placeholders[1].text_frame
    tf.text = lines[0]
    for ln in lines[1:]:
        tf.add_paragraph().text = ln

prs.save("/workspace/output.pptx")
```

## 约束
- 每页要点不超过 6 条，每条不超过 30 字
- 用户指定页数时严格执行（如"5 页"= 标题页 + 4 内容页，或按用户口径）

## 常见报错
- IndexError: slide_layouts 序号越界 → 默认模板只有 11 个版式（0~10）
- 文件保存后 /workspace 找不到 → 检查是否拼写为 /workspace（不是 ~/workspace）""",
    },
    "make-chart": {
        "description": "用 matplotlib 在沙箱中生成统计图表 PNG（柱状图/折线图/饼图）。当用户要求画图、绘图、数据可视化、生成图表时使用。",
        "body": """# 生成统计图表

## 步骤
1. 使用 run_python 执行 matplotlib 代码（沙箱已预装）
2. 中文必须先设置字体，否则中文显示为方块：
   plt.rcParams["font.sans-serif"] = ["WenQuanYi Zen Hei", "SimHei", "DejaVu Sans"]
   plt.rcParams["axes.unicode_minus"] = False
3. 保存到 /workspace/<图表名>.png（dpi=150）
4. 保存后确认文件存在

## 代码模板
```python
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

plt.rcParams["font.sans-serif"] = ["WenQuanYi Zen Hei", "SimHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False

fig, ax = plt.subplots(figsize=(8, 5))
ax.bar(labels, values)
ax.set_title("图表标题")
ax.set_xlabel("横轴")
ax.set_ylabel("纵轴")
fig.tight_layout()
fig.savefig("/workspace/chart.png", dpi=150)
```

## 选型
- 类别对比 → 柱状图；趋势随时间 → 折线图；占比构成 → 饼图""",
    },
    "file-report": {
        "description": "批量读取目录文件、汇总统计并生成 Markdown 报告。当用户要求整理文件、盘点目录、生成文件清单报告、批量分析文件时使用。",
        "body": """# 文件盘点与报告

## 步骤
1. 用 mcp_fs_list_directory 或 mcp_fs_directory_tree 获取目标目录清单
2. 需要文件内容摘要时用 mcp_fs_read_file（二进制只记大小与类型）
3. 统计：文件数、总大小、按扩展名分类计数
4. 用 mcp_fs_write_file 将报告写入 /workspace/report.md

## 报告结构
```markdown
# 目录盘点报告
- 盘点对象 / 时间 / 文件总数 / 总大小
## 按类型统计
| 扩展名 | 数量 | 总大小 |
## 明细
| 文件名 | 大小 | 修改时间 |
```

## 约束
- 只读盘点，除非用户明确要求，不移动/删除任何文件
- 大目录（>500 文件）先输出统计概要，明细征询用户是否展开""",
    },
}

VALID_QUERIES = [
    ("帮我做一份 5 页的 PPT，主题是 GPU 服务器选型", "make-ppt"),
    ("生成一份项目汇报用的演示文稿", "make-ppt"),
    ("画一个柱状图展示每月销量对比", "make-chart"),
    ("整理 workspace 目录并生成文件清单报告", "file-report"),
    ("计算 1135*2249 等于多少", "(应低分/无命中)"),
    ("国庆北京五天旅游行程规划", "(应低分/无命中)"),
]


def embed(text: str) -> list:
    payload = json.dumps({"input": text, "model": "bge"}).encode("utf-8")
    req = urllib.request.Request(
        EMB_URL, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["data"][0]["embedding"]


def vec_lit(v: list) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


def main(argv=None):
    global EMB_URL

    ap = argparse.ArgumentParser(description="skills 表初始化 + 离线检索验证（v4.1）")
    ap.add_argument("--dsn", default=None,
                    help="libpq 连接串；缺省读环境变量 SKILL_PG_DSN，二者皆空则退出 78")
    ap.add_argument("--emb-url", default=EMB_URL, help="bge 向量服务地址")
    a = ap.parse_args(argv)

    EMB_URL = a.emb_url
    # 守卫负责"缺就退出 78 + 说清缺哪项"，不再由本脚本兜底弱口令
    enforce("skill_setup", source={"PG_DSN": a.dsn if a.dsn else os.environ.get("SKILL_PG_DSN", ""),
                                   "EMB_URL": EMB_URL})

    conn = psycopg2.connect(cfg.require("PG_DSN"))
    cur = conn.cursor()

    cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
    cur.execute(
        """CREATE TABLE IF NOT EXISTS skills (
             id serial PRIMARY KEY,
             name text UNIQUE NOT NULL,
             description text NOT NULL,
             body text NOT NULL,
             embedding vector(512),
             enabled boolean DEFAULT true,
             created_at timestamptz DEFAULT now())"""
    )

    for name, sk in SKILLS.items():
        d_vec = embed(sk["description"])
        print(f"[insert] {name}: desc_vec dim={len(d_vec)}")
        cur.execute(
            """INSERT INTO skills (name, description, body, embedding)
               VALUES (%s, %s, %s, %s::vector)
               ON CONFLICT (name) DO UPDATE
                 SET description = EXCLUDED.description,
                     body = EXCLUDED.body,
                     embedding = EXCLUDED.embedding""",
            (name, sk["description"], sk["body"], vec_lit(d_vec)),
        )
    conn.commit()

    print("\n==== 离线检索验证（query 带指令前缀， 余弦距离 d，相似度 s=1-d）====")
    for q, expect in VALID_QUERIES:
        q_vec = vec_lit(embed(QUERY_INSTR + q))
        cur.execute(
            """SELECT name, embedding <=> %s::vector AS dist
               FROM skills WHERE enabled ORDER BY embedding <=> %s::vector LIMIT 3""",
            (q_vec, q_vec),
        )
        rows = cur.fetchall()
        sims = ", ".join(f"{n}={1 - d:.3f}" for n, d in rows)
        hit = rows[0][0] if rows and (1 - rows[0][1]) >= 0.5 else "(低于阈值0.5)"
        print(f"Q: {q[:24]:<26} 期望:{expect:<14} top3: {sims}  => 命中: {hit}")

    cur.close()
    conn.close()
    print("\nSKILL_SETUP_DONE")


if __name__ == "__main__":
    main()
