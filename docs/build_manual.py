#!/usr/bin/env python3
"""Build the browsable HTML manual from the Markdown sources in docs/.

The Markdown under docs/zh and docs/en is the single source of truth. This script renders both
language trees into a static site under manual/ (Chinese) and manual/en/ (English). It has no
third-party dependencies so it runs on a bare Ubuntu box.

Usage:
    python3 docs/build_manual.py              # build both languages
    python3 docs/build_manual.py --lang zh    # Chinese only
    python3 docs/build_manual.py --out /tmp/m # write elsewhere (useful for a dry check)

Layout produced:

    manual/
    ├── index.html                 landing page
    ├── guide/01-overview.html …   one page per chapter
    └── assets/manual.css, manual.js
    manual/en/                     same tree, English
"""

import argparse
import html
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"

# Chapter registry. Order here drives sidebar order and prev/next links.
# (file stem, group, zh title, en title)
CHAPTERS = [
    ("01-overview", "guide", "产品定位与能力全景", "Product Positioning and Capability Map"),
    ("02-architecture", "guide", "架构与组件契约", "Architecture and Component Contracts"),
    ("03-deploy", "guide", "部署指南", "Deployment Guide"),
    ("04-portal", "guide", "门户总览", "Portal Overview"),
    ("05-testcenter", "guide", "测试中心与测试集", "Test Center and Test Suites"),
    ("06-console", "guide", "智能对话控制台", "Agent Console"),
    ("07-knowledge", "guide", "知识库", "Knowledge Base"),
    ("08-observability", "guide", "可观测性", "Observability"),
    ("09-ops", "guide", "运维操作", "Operations"),
    ("10-settings", "guide", "系统配置", "System Settings"),
    ("11-faq", "guide", "常见问题", "FAQ"),
    ("12-multiuser", "guide", "多用户与隔离", "Multi-user and Isolation"),
    ("13-scale", "guide", "集群伸缩", "Cluster Scaling"),
    ("20-api", "dev", "HTTP API 参考", "HTTP API Reference"),
    ("21-cli", "dev", "命令行参考", "CLI Reference"),
    ("22-configuration", "dev", "配置参考", "Configuration Reference"),
    ("23-test-dsl", "dev", "测试任务与判据 DSL", "Test Task and Criteria DSL"),
    ("24-development", "dev", "开发与扩展", "Development and Extension"),
    ("25-security", "dev", "安全模型", "Security Model"),
    ("26-troubleshooting", "dev", "排障手册", "Troubleshooting Guide"),
]

GROUP_LABEL = {
    "zh": {"guide": "用户指南", "dev": "开发者参考"},
    "en": {"guide": "User guide", "dev": "Developer reference"},
}

UI = {
    "zh": {
        "site": "AgentStackDyno 文档",
        "home": "文档首页",
        "filter": "筛选目录…",
        "prev": "上一篇",
        "next": "下一篇",
        "lang": "English",
        "lead": "多组件 AI Agent 平台 · 文档",
        "intro": "13 章用户指南 + 7 篇开发者参考。两棵语言树文件同名同序，可逐页对照。",
    },
    "en": {
        "site": "AgentStackDyno Docs",
        "home": "Documentation home",
        "filter": "Filter…",
        "prev": "Previous",
        "next": "Next",
        "lang": "简体中文",
        "lead": "Multi-component AI agent platform · Documentation",
        "intro": "13 user-guide chapters plus 7 developer references. The two language trees share file names and order.",
    },
}


# ----------------------------------------------------------------------------- markdown

def inline(s):
    """Inline formatting: code, bold, italic, links. Code spans are protected first."""
    spans = []

    def keep(m):
        spans.append(m.group(1))
        return "\x00%d\x00" % (len(spans) - 1)

    s = re.sub(r"`([^`]+)`", keep, s)
    s = html.escape(s, quote=False)
    # README.md is the site index; every content page sits one level below it
    s = re.sub(r"\]\(README\.md(#[^)]*)?\)", r"](../index.html\1)", s)
    # relative .md links become .html so they resolve inside the built site
    s = re.sub(r"\[([^\]]+)\]\(([^)\s]+?)\.md(#[^)]*)?\)", r'<a href="\2.html\3">\1</a>', s)
    s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", s)
    s = re.sub(r"\x00(\d+)\x00", lambda m: "<code>" + html.escape(spans[int(m.group(1))], quote=False) + "</code>", s)
    return s


def slug(text, seen):
    t = re.sub(r"[^\w\u4e00-\u9fff -]", "", text).strip().lower().replace(" ", "-")
    t = t or "sec"
    base, n = t, 1
    while t in seen:
        n += 1
        t = "%s-%d" % (base, n)
    seen.add(t)
    return t


def render_md(text, lang):
    """A deliberately small Markdown renderer covering what the docs actually use."""
    lines = text.split("\n")
    out, i = [], 0
    seen_anchor = set()
    in_list = None      # "ul" / "ol"
    para = []

    def flush_para():
        if para:
            out.append("<p>" + inline(" ".join(para)) + "</p>")
            para.clear()

    def close_list():
        nonlocal in_list
        if in_list:
            out.append("</%s>" % in_list)
            in_list = None

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        # fenced code
        if stripped.startswith("```"):
            flush_para()
            close_list()
            i += 1
            buf = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            i += 1
            out.append("<pre><code>" + html.escape("\n".join(buf)) + "</code></pre>")
            continue

        # heading
        m = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if m:
            flush_para()
            close_list()
            level = len(m.group(1))
            title = m.group(2).strip()
            aid = slug(title, seen_anchor)
            if level == 1:
                # page title: rendered by the caller, skip
                i += 1
                continue
            out.append('<h%d id="%s">%s</h%d>' % (level, aid, inline(title), level))
            i += 1
            continue

        # horizontal rule
        if re.match(r"^-{3,}$", stripped):
            flush_para()
            close_list()
            out.append("<hr>")
            i += 1
            continue

        # table
        if stripped.startswith("|") and i + 1 < len(lines) and re.match(r"^\|[\s\-:|]+\|$", lines[i + 1].strip()):
            flush_para()
            close_list()

            def cells(row):
                row = row.strip().strip("|")
                return [c.strip() for c in re.split(r"(?<!\\)\|", row)]

            head = cells(lines[i])
            i += 2
            body = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                body.append(cells(lines[i]))
                i += 1
            t = ["<div class=\"tw\"><table><thead><tr>"]
            t += ["<th>" + inline(c) + "</th>" for c in head]
            t.append("</tr></thead><tbody>")
            for row in body:
                row = (row + [""] * len(head))[:len(head)]
                t.append("<tr>" + "".join("<td>" + inline(c) + "</td>" for c in row) + "</tr>")
            t.append("</tbody></table></div>")
            out.append("".join(t))
            continue

        # blockquote
        if stripped.startswith(">"):
            flush_para()
            close_list()
            buf = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                buf.append(lines[i].strip().lstrip(">").strip())
                i += 1
            body = " ".join(buf).strip()
            cls = "note"
            m2 = re.match(r"^\*\*([^*]+)\*\*\s*(.*)$", body)
            if m2:
                body = "<strong>%s</strong> %s" % (html.escape(m2.group(1), quote=False), inline(m2.group(2)))
            else:
                body = inline(body)
            out.append('<div class="%s">%s</div>' % (cls, body))
            continue

        # lists
        m = re.match(r"^([-*]|\d+\.)\s+(.*)$", stripped)
        if m:
            flush_para()
            kind = "ol" if m.group(1)[0].isdigit() else "ul"
            if in_list != kind:
                close_list()
                out.append("<%s>" % kind)
                in_list = kind
            item = m.group(2)
            i += 1
            # continuation lines (indented) belong to the same item
            while i < len(lines) and lines[i].startswith("  ") and lines[i].strip() and not re.match(r"^\s*([-*]|\d+\.)\s", lines[i]):
                item += " " + lines[i].strip()
                i += 1
            out.append("<li>" + inline(item) + "</li>")
            continue

        # blank
        if not stripped:
            flush_para()
            close_list()
            i += 1
            continue

        para.append(stripped)
        i += 1

    flush_para()
    close_list()
    return "\n".join(out)


# ----------------------------------------------------------------------------- template

CSS = """
:root{--ink:#1a2233;--ink2:#4a5568;--ink3:#718096;--line:#e2e8f0;--bg:#f7f9fc;--card:#fff;
--blue:#2b6cb0;--blue-l:#ebf4ff;--nav:#16233a;--code:#0f172a;--ok:#2f855a;--warn:#b7791f}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.75 "Microsoft YaHei","PingFang SC","Helvetica Neue",Arial,sans-serif}
a{color:var(--blue);text-decoration:none}
a:hover{text-decoration:underline}
.banner{position:sticky;top:0;z-index:30;display:flex;align-items:center;gap:14px;
padding:0 22px;height:56px;background:linear-gradient(90deg,var(--nav),#22385c);color:#fff}
.bmark{display:inline-flex;align-items:center;justify-content:center;width:28px;height:28px;
border-radius:6px;background:#2b6cb0;font-weight:700;font-size:13px;letter-spacing:.5px}
.bname{font-weight:600;font-size:15px}
.bsp{flex:1}
.blang{color:#cfe0f5;font-size:13px;border:1px solid rgba(255,255,255,.28);
padding:4px 11px;border-radius:14px}
.blang:hover{background:rgba(255,255,255,.12);text-decoration:none}
.bmenu{display:none;background:none;border:0;color:#fff;font-size:20px;cursor:pointer}
.wrap{display:flex;max-width:1320px;margin:0 auto;align-items:flex-start}
.side{width:266px;flex:0 0 266px;position:sticky;top:56px;height:calc(100vh - 56px);
overflow-y:auto;padding:18px 14px 40px;border-right:1px solid var(--line);background:#fff}
.shome{display:block;padding:7px 10px;border-radius:6px;font-size:13.5px;color:var(--ink2);margin-bottom:10px}
.shome:hover{background:var(--blue-l)}
.sfilter{width:100%;padding:7px 10px;border:1px solid var(--line);border-radius:6px;
font-size:13px;margin-bottom:14px;outline:none;font-family:inherit}
.sfilter:focus{border-color:var(--blue)}
.sgroup{font-size:11.5px;letter-spacing:1.2px;color:var(--ink3);text-transform:uppercase;
padding:12px 10px 6px;font-weight:600}
.side a.it{display:block;padding:6px 10px;border-radius:6px;font-size:13.5px;color:var(--ink2);line-height:1.5}
.side a.it:hover{background:var(--blue-l);text-decoration:none}
.side a.it.on{background:var(--blue-l);color:var(--blue);font-weight:600;box-shadow:inset 2px 0 0 var(--blue)}
.main{flex:1;min-width:0;padding:34px 40px 80px}
.article{max-width:900px}
.crumb{font-size:12.5px;color:var(--ink3);margin-bottom:14px}
.crumb a{color:var(--ink3)}
h1{font-size:27px;margin:0 0 14px;line-height:1.35;font-weight:700}
.lead{font-size:15px;color:var(--ink2);background:#fff;border-left:3px solid var(--blue);
padding:12px 16px;border-radius:0 6px 6px 0;margin:0 0 26px}
h2{font-size:20px;margin:36px 0 12px;padding-top:8px;font-weight:700;
border-top:1px solid var(--line)}
h3{font-size:16.5px;margin:24px 0 8px;font-weight:600;color:#22385c}
h4{font-size:15px;margin:18px 0 6px;font-weight:600}
p{margin:11px 0}
ul,ol{margin:11px 0;padding-left:24px}
li{margin:5px 0}
code{background:var(--blue-l);color:#1a4e8a;padding:1px 5px;border-radius:4px;
font:13px/1.5 Consolas,"Courier New",monospace;word-break:break-word}
pre{background:var(--code);color:#e6edf7;padding:15px 17px;border-radius:8px;overflow-x:auto;
margin:14px 0;font:13px/1.65 Consolas,"Courier New",monospace}
pre code{background:none;color:inherit;padding:0;font-size:13px}
.tw{overflow-x:auto;margin:16px 0;background:#fff;border:1px solid var(--line);border-radius:8px}
table{border-collapse:collapse;width:100%;font-size:13.5px}
th{background:#eaf2fb;color:#1a365d;text-align:left;font-weight:600;padding:9px 12px;
border-bottom:1px solid var(--line);white-space:nowrap}
td{padding:9px 12px;border-bottom:1px solid #eef2f7;vertical-align:top;word-break:normal;overflow-wrap:break-word}
td:first-child code,th:first-child code{white-space:nowrap}
tbody tr:last-child td{border-bottom:0}
tbody tr:nth-child(even){background:#fcfdff}
blockquote,.note{margin:16px 0;padding:12px 16px;background:#fff;border-left:3px solid var(--blue);
border-radius:0 6px 6px 0;font-size:14px;color:var(--ink2)}
.note strong:first-child{color:var(--blue)}
hr{border:0;border-top:1px solid var(--line);margin:28px 0}
.pager{display:flex;gap:12px;margin-top:44px;padding-top:22px;border-top:1px solid var(--line)}
.pager a{flex:1;background:#fff;border:1px solid var(--line);border-radius:8px;
padding:11px 14px;font-size:13.5px}
.pager a:hover{border-color:var(--blue);text-decoration:none}
.pager .lbl{display:block;font-size:11.5px;color:var(--ink3);margin-bottom:3px}
.pager .nxt{text-align:right}
.hero{background:linear-gradient(135deg,#16233a,#2b6cb0);color:#fff;border-radius:12px;
padding:34px 32px;margin-bottom:30px}
.hero h1{color:#fff;margin:0 0 10px}
.hero p{color:#d6e4f5;margin:0;font-size:14.5px}
.tags{display:flex;gap:8px;flex-wrap:wrap;margin-top:18px}
.tags span{font-size:12px;padding:4px 10px;border-radius:12px;background:rgba(255,255,255,.14);
border:1px solid rgba(255,255,255,.2)}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:14px;margin:20px 0}
.card{background:#fff;border:1px solid var(--line);border-radius:9px;padding:16px 18px}
.card b{display:block;font-size:14px;margin-bottom:6px;color:#1a365d}
.card p{margin:0;font-size:13px;color:var(--ink2)}
.card a{font-size:13px}
@media(max-width:960px){
 .bmenu{display:block}
 .side{position:fixed;left:0;top:56px;bottom:0;z-index:25;transform:translateX(-100%);
 transition:transform .2s;box-shadow:0 8px 24px rgba(0,0,0,.12)}
 body.open .side{transform:none}
 .main{padding:22px 18px 60px}
 h1{font-size:23px}
}
"""

JS = """
(function(){
  var b=document.getElementById('bmenu');
  if(b){b.addEventListener('click',function(){document.body.classList.toggle('open');});}
  var f=document.getElementById('sfilter');
  if(f){
    var links=[].slice.call(document.querySelectorAll('.side a.it'));
    var heads=[].slice.call(document.querySelectorAll('.side .sgroup'));
    f.addEventListener('input',function(){
      var q=f.value.trim().toLowerCase();
      links.forEach(function(a){
        var hit=!q||a.textContent.toLowerCase().indexOf(q)>=0;
        a.style.display=hit?'':'none';
      });
      heads.forEach(function(h){
        var n=h.nextElementSibling,any=false;
        while(n&&n.classList&&n.classList.contains('it')){
          if(n.style.display!=='none'){any=true;break;}
          n=n.nextElementSibling;
        }
        h.style.display=any?'':'none';
      });
    });
  }
})();
"""


def nav_html(lang, current, prefix):
    """Static sidebar. prefix is the relative path back to the manual root."""
    items = []
    for group in ("guide", "dev"):
        items.append('<div class="sgroup">%s</div>' % GROUP_LABEL[lang][group])
        for stem, g, zh, en in CHAPTERS:
            if g != group:
                continue
            title = zh if lang == "zh" else en
            cls = ' class="it on"' if stem == current else ' class="it"'
            items.append('<a%s href="%sguide/%s.html">%s</a>' % (cls, prefix, stem, html.escape(title)))
    return "\n".join(items)


def page(lang, title, body, current=None, prefix="../", pager=""):
    ui = UI[lang]
    # Language switch. The trees are asymmetric on disk: Chinese lives at manual/,
    # English at manual/en/, so each side computes its own relative path.
    if lang == "zh":
        other_href = (prefix + "en/guide/%s.html" % current) if current else (prefix + "en/index.html")
    else:
        other_href = ("../../guide/%s.html" % current) if current else "../index.html"
    return """<!DOCTYPE html>
<html lang="%(hl)s">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%(title)s · %(site)s</title>
<link rel="stylesheet" href="%(prefix)sassets/manual.css">
</head>
<body>
<header class="banner">
  <button class="bmenu" id="bmenu" aria-label="menu">☰</button>
  <a class="bmark" href="%(prefix)sindex.html">AS</a>
  <span class="bname">%(site)s</span>
  <span class="bsp"></span>
  <a class="blang" href="%(other_href)s">%(lang)s</a>
</header>
<div class="wrap">
  <aside class="side">
    <a class="shome" href="%(prefix)sindex.html">⌂ %(home)s</a>
    <input class="sfilter" id="sfilter" placeholder="%(filter)s" autocomplete="off">
    %(nav)s
  </aside>
  <main class="main">
    <article class="article">
%(body)s
%(pager)s
    </article>
  </main>
</div>
<script src="%(prefix)sassets/manual.js"></script>
</body>
</html>
""" % {
        "hl": "zh-CN" if lang == "zh" else "en",
        "title": html.escape(title),
        "site": ui["site"],
        "prefix": prefix,
        "other_href": other_href,
        "lang": ui["lang"],
        "home": ui["home"],
        "filter": ui["filter"],
        "nav": nav_html(lang, current, prefix),
        "body": body,
        "pager": pager,
    }


def strip_front(text):
    """Split off the H1 title and the language-switch line; return (title, lede, rest)."""
    lines = text.split("\n")
    title = ""
    lede = ""
    out = []
    for idx, line in enumerate(lines):
        s = line.strip()
        if not title and s.startswith("# "):
            title = s[2:].strip()
            continue
        if not lede and ("简体中文" in s and "English" in s and s.startswith(("[", "**"))):
            continue
        out.append(line)
    body = "\n".join(out)
    m = re.search(r"^>\s+(.*)$", body, re.M)
    if m:
        lede = m.group(1).strip()
        body = body.replace(m.group(0), "", 1)
    return title, lede, body


def build_lang(lang, outdir):
    src = DOCS / lang
    if not src.is_dir():
        print("  skip %s (no source)" % lang, file=sys.stderr)
        return 0
    base = outdir / ("" if lang == "zh" else "en")
    guide_dir = base / "guide"
    guide_dir.mkdir(parents=True, exist_ok=True)
    ui = UI[lang]

    # assets
    (base / "assets").mkdir(parents=True, exist_ok=True)
    (base / "assets" / "manual.css").write_text(CSS, encoding="utf-8")
    (base / "assets" / "manual.js").write_text(JS, encoding="utf-8")

    order = [c[0] for c in CHAPTERS]
    count = 0
    for stem, group, zh, en in CHAPTERS:
        f = src / (stem + ".md")
        if not f.exists():
            print("  missing %s/%s.md" % (lang, stem), file=sys.stderr)
            continue
        raw = f.read_text(encoding="utf-8")
        title, lede, body_md = strip_front(raw)
        title = title or (zh if lang == "zh" else en)
        content = render_md(body_md, lang)

        head = ['<div class="crumb"><a href="../index.html">%s</a> / %s</div>' %
                (ui["home"], html.escape(GROUP_LABEL[lang][group]))]
        head.append("<h1>%s</h1>" % html.escape(title))
        if lede:
            head.append('<p class="lead">%s</p>' % inline(lede))

        # pager
        i = order.index(stem)
        pager = []
        if i > 0:
            p = order[i - 1]
            pt = next(c[2] if lang == "zh" else c[3] for c in CHAPTERS if c[0] == p)
            pager.append('<a href="%s.html"><span class="lbl">← %s</span>%s</a>' % (p, ui["prev"], html.escape(pt)))
        if i < len(order) - 1:
            n = order[i + 1]
            nt = next(c[2] if lang == "zh" else c[3] for c in CHAPTERS if c[0] == n)
            pager.append('<a class="nxt" href="%s.html"><span class="lbl">%s →</span>%s</a>' % (n, ui["next"], html.escape(nt)))
        pager_html = '<div class="pager">%s</div>' % "".join(pager) if pager else ""

        out = page(lang, title, "\n".join(head) + "\n" + content, current=stem, prefix="../", pager=pager_html)
        (guide_dir / (stem + ".html")).write_text(out, encoding="utf-8")
        count += 1

    # index page
    cards = []
    for stem, group, zh, en in CHAPTERS:
        t = zh if lang == "zh" else en
        cards.append('<div class="card"><b><a href="guide/%s.html">%s</a></b><p>%s</p></div>'
                     % (stem, html.escape(t), GROUP_LABEL[lang][group]))
    hero = """<div class="hero">
  <h1>AgentStackDyno</h1>
  <p>%s</p>
  <div class="tags"><span>v4.35</span><span>%s</span><span>%s</span></div>
</div>
<p>%s</p>
<h2>%s</h2>
<div class="cards">%s</div>""" % (
        ui["lead"],
        "20 篇" if lang == "zh" else "20 pages",
        "中文 + English" if lang == "zh" else "Chinese + English",
        ui["intro"],
        ui["home"],
        "".join(cards),
    )
    (base / "index.html").write_text(page(lang, "Index", hero, current=None, prefix="./"), encoding="utf-8")
    return count + 1


def main():
    ap = argparse.ArgumentParser(description="Build the HTML manual from docs/*.md")
    ap.add_argument("--lang", choices=["zh", "en", "both"], default="both")
    ap.add_argument("--out", default=None, help="output directory (default: manual/)")
    args = ap.parse_args()

    outdir = Path(args.out) if args.out else (ROOT / "manual")
    outdir.mkdir(parents=True, exist_ok=True)

    langs = ["zh", "en"] if args.lang == "both" else [args.lang]
    total = 0
    for lang in langs:
        n = build_lang(lang, outdir)
        print("  %-3s %d pages -> %s" % (lang, n, outdir / ("" if lang == "zh" else "en")))
        total += n

    # drop the old screenshot directory if it is still around: the manual is text-only now
    shots = outdir / "assets" / "shots"
    if shots.is_dir():
        shutil.rmtree(shots)
        print("  removed legacy screenshot directory: %s" % shots)
    print("built %d pages" % total)


if __name__ == "__main__":
    main()
