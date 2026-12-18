#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""reportgen — AgentStack v2.8 测试报告生成器（stdlib only，自包含统一模板）。

用法: reportgen.py <reports/<ts>_<suite>.json> [html输出目录]
数据补充: Langfuse v2 API（跑测窗口 tokens / GENERATION 计数 / 延迟）
         + Prometheus query_range（四节点 CPU/内存峰值）。
输出:   <输出目录>/<同名>.html（默认 reports/html/）
口径:   tokens 按时间窗归属——串行(conc=1)附加逐任务 tokens，并发仅套件级；
        Langfuse 批量入库有 10~25s 延迟，生成前等待追平（REPORTGEN_LF_WAIT 可调）。
"""
import base64
import datetime
import json
import os
import sys
import time
import urllib.parse
import urllib.request

_CH_PW_CACHE = None


def _ch_password():
    """ClickHouse 口令：环境变量优先，其次读观测栈 .env。

    v4.1：不再用 "change_me_langfuse_ch" 兜底。真实环境的口令由
    prepare_components.sh 随机生成，写死的默认值永远对不上——症状是报告里的
    token/延迟恒为 0（连接被拒后被 except 吞掉，看起来像"这窗口没数据"）。
    """
    global _CH_PW_CACHE
    if _CH_PW_CACHE is not None:
        return _CH_PW_CACHE
    v = os.environ.get("LANGFUSE_CH_PASSWORD", "")
    if not v:
        path = os.environ.get("LANGFUSE_ENV_FILE") or "/opt/agentstack/langfuse/.env"
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    if line.startswith("CLICKHOUSE_PASSWORD="):
                        v = line.split("=", 1)[1].strip()
                        break
        except OSError:
            pass
    _CH_PW_CACHE = v
    return v



BASE = os.path.dirname(os.path.abspath(__file__))
REPORTS_DIR = os.path.join(BASE, "reports")
CONF_PATH = "/etc/agentstack/agentstack.conf"


def _cluster_topo():
    """v3.4：从 /etc/agentstack/cluster.json 派生 (nodes, portal_ip, obs_ip)。
    缺失/畸形时回退内置 主节点常量（兼容存量环境直跑，禁止在节点名/IP 上新增硬编码）。"""
    _fallback_nodes = [("agent-01", "192.0.2.10"), ("agent-02", "192.0.2.11"),
                       ("agent-02b", "192.0.2.12"), ("agent-03", "192.0.2.13")]
    try:
        with open("/etc/agentstack/cluster.json", encoding="utf-8") as f:
            topo = json.load(f)
        ns = [n for n in topo.get("nodes", []) if n.get("name") and n.get("ip")]
        if not ns:
            raise ValueError("cluster.json nodes 为空")
        nodes = [(n["name"], n["ip"]) for n in ns]
        portal_ip = next((n["ip"] for n in ns if n.get("role") == "orch"), ns[0]["ip"])
        obs_ip = next((n["ip"] for n in ns if n.get("role") == "obs"), portal_ip)
        return nodes, portal_ip, obs_ip
    except (OSError, ValueError, KeyError, TypeError):
        return _fallback_nodes, "192.0.2.10", "192.0.2.13"


_NODES, _PORTAL_IP, _OBS_IP = _cluster_topo()
PROM_URL = os.environ.get("PROM_URL", "http://%s:9090" % _OBS_IP)
LF_WAIT = float(os.environ.get("REPORTGEN_LF_WAIT", "20"))
SELF_VER = "reportgen v1.1（v3.6：环境信息卡 + 性能过程曲线）"

NODES = _NODES
IP2NAME = {ip: name for name, ip in NODES}
# v3.4：回放与数据源链接由 cluster.json 派生（portal 所在编排节点），不再硬编码 主节点 IP
LF_PUBLIC = "http://%s:8200/lf-autologin" % _PORTAL_IP
GF_PUBLIC = "http://%s:3400" % _PORTAL_IP

# ---- 统一模板（unified-html-style，%%CONTENT%% 为正文占位）----
PAGE_SHELL = base64.b64decode("PCFET0NUWVBFIGh0bWw+CjxodG1sIGxhbmc9InpoLUNOIj4KPGhlYWQ+CjxtZXRhIGNoYXJzZXQ9IlVURi04Ij4KPG1ldGEgbmFtZT0idmlld3BvcnQiIGNvbnRlbnQ9IndpZHRoPWRldmljZS13aWR0aCwgaW5pdGlhbC1zY2FsZT0xLjAiPgo8dGl0bGU+e3tUSVRMRX19PC90aXRsZT4KPCEtLQogID09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PQogIOe7n+S4gCBIVE1MIOi+k+WHuuaooeadvyDCtyDllYbliqHok50gLyDlvq7ova/pm4Xpu5EgLyDlnKjnur/pmIXor7vniYgKICDkvb/nlKjmlrnlvI8o55SxIFdvcmtCdWRkeSDmiafooYwpOgogIDEuIOWkjeWItuacrOaWh+S7tueahOWujOaVtOmqqOaetihoZWFkIOS4reeahCA8c3R5bGU+44CBYm9keSDkuK3nmoQgLmxheW91dC8udG9jLy5jb250ZW50IOe7k+aehCkKICAyLiDlsIYge3tUSVRMRX19IOabv+aNouS4uuecn+Wunuagh+mimCzlsIYgQ09OVEVOVCDljaDkvY3nrKYo5Zyo5q2j5paHIGFydGljbGUg5LitKeabv+aNouS4uue0oOadkOi9rOaNouWQjueahOato+aWhwogIDMuIOato+aWh+WGheWuueWPquS9v+eUqOS4i+aWuSBDU1Mg5Y+Y6YeP5a6a5LmJ55qE6aKc6Imy5LiO5a2X5L2TLOS4jeW+l+WHuueOsOehrOe8lueggeminOiJsgogIDQuIOebruW9leeUseW6lemDqCA8c2NyaXB0PiDoh6rliqjku44gaDEtaDMg55Sf5oiQLOaXoOmcgOaJi+WGmQogIDUuIG1lcm1haWQg5Zu+OuaKiuWbvua6kOeggeaUvuWFpSA8ZGl2IGNsYXNzPSJtZXJtYWlkLWNhcmQiPjxkaXYgY2xhc3M9Im1lcm1haWQiPuKApjwvZGl2PjwvZGl2PiwKICAgICDmqKHmnb/lt7LlhoXnva4gQ0ROIOiEmuacrOiHquWKqOa4suafkzvnprvnur/njq/looPlj6/mioogbWVybWFpZC5taW4uanMg5YaF5a655YaF5bWM5pu/5o2iCiAgNi4g5YaF6IGUIFNWRyAvIEhUTUwg5YiG5bGC5p625p6E5Zu+KC5hcmNoLWNvbXBsZXgpOuWOn+agt+S/neeVmee7k+aehOS4juiKgueCueaWh+WtlywKICAgICDlpZfnlKjmnKzmqKHmnb/lr7nlupTmoLflvI/ljbPlj68o6KeBIDcuNiAvIDcuNyDoioIpCiAgPT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09Ci0tPgo8c3R5bGU+Ci8qID09PT09PT09PT09PSAxLiDorr7orqHku6TniYwoQ1NTIOWPmOmHjynigJTigJTmiYDmnInpopzoibIv5a2X5L2T55qE5ZSv5LiA5p2l5rqQID09PT09PT09PT09PSAqLwo6cm9vdCB7CiAgLyog5ZWG5Yqh6JOd6Imy5p2/ICovCiAgLS1wcmltYXJ5OiAjMWU1YWE4OyAgICAgICAgICAvKiDkuLvoibI65ZWG5Yqh6JOdLOeUqOS6jiBoMy9oNOOAgemTvuaOpeOAgeW8uuiwg+WFg+e0oCAqLwogIC0tcHJpbWFyeS1kYXJrOiAjMTY0MjdkOyAgICAgLyog5rex6JOdOueUqOS6jiBoMS9oMuOAgeihqOWktOiDjOaZr+OAgeebruW9lea/gOa0u+aAgSAqLwogIC0tcHJpbWFyeS1saWdodDogI2U4ZjBmYTsgICAgLyog5rWF6JOdOueUqOS6juW8leeUqOWdly/mj5DnpLrmoYblupXoibLjgIHooajmoLzpmpTooYzjgIHku6PnoIHlnZflupUgKi8KICAtLWFjY2VudDogI2Q5NzcwNjsgICAgICAgICAgIC8qIOeQpeePgOW8uuiwg+iJsjrku4XnlKjkuo7lsJHph4/ngrnnvIAo5aaCIuazqOaEjyLmj5DnpLrjgIHlhbPplK7moIfms6gpICovCiAgLS1iZzogI2Y1ZjdmYTsgICAgICAgICAgICAgICAvKiDpobXpnaLog4zmma8gKi8KICAtLXN1cmZhY2U6ICNmZmZmZmY7ICAgICAgICAgIC8qIOWGheWuueWNoeeJh+iDjOaZryAqLwogIC0tdGV4dDogIzJkMzc0ODsgICAgICAgICAgICAgLyog5q2j5paH5paH5a2XICovCiAgLS10ZXh0LXNlY29uZGFyeTogIzZiNzI4MDsgICAvKiDmrKHopoHmloflrZco5pGY6KaB44CB5rOo6YeK44CB55uu5b2V5qyh57qn6aG5KSAqLwogIC0tYm9yZGVyOiAjZDllMmVjOyAgICAgICAgICAgLyog5YiG6ZqU57q/44CB6KGo5qC86L655qGGICovCiAgLS1jb2RlLWJnOiAjZjBmNGY5OyAgICAgICAgICAvKiDku6PnoIHlnZfog4zmma8gKi8KICAtLXN1Y2Nlc3M6ICMyZjg1NWE7ICAgICAgICAgIC8qIOaIkOWKny/pgJrov4fnsbvnirbmgIEgKi8KICAtLXdhcm5pbmc6ICNiNzc5MWY7ICAgICAgICAgIC8qIOitpuWRiuexu+eKtuaAgSAqLwogIC0tZGFuZ2VyOiAjYzUzMDMwOyAgICAgICAgICAgLyog6ZSZ6K+vL+mjjumZqeexu+eKtuaAgSAqLwoKICAvKiDlrZfkvZPmoIgo5b6u6L2v6ZuF6buR5LyY5YWILOiHquWKqOmZjee6pzvku6PnoIHlnZfkuK3mlofkuZ/lm57okL3liLDlvq7ova/pm4Xpu5Es5L+d6K+B5YWo5paH5a2X5L2T57uf5LiAKSAqLwogIC0tZm9udC1zYW5zOiAiTWljcm9zb2Z0IFlhSGVpIiwgIuW+rui9r+mbhem7kSIsICJQaW5nRmFuZyBTQyIsICJOb3RvIFNhbnMgU0MiLAogICAgICAgICAgICAgICAiSGVsdmV0aWNhIE5ldWUiLCBBcmlhbCwgc2Fucy1zZXJpZjsKICAtLWZvbnQtbW9ubzogQ29uc29sYXMsICJDb3VyaWVyIE5ldyIsICJNaWNyb3NvZnQgWWFIZWkiLCAi5b6u6L2v6ZuF6buRIiwgbW9ub3NwYWNlOwoKICAvKiDniYjlvI8gKi8KICAtLWNvbnRlbnQtd2lkdGg6IDg4MHB4OwogIC0tdG9jLXdpZHRoOiAyNTBweDsKICAtLXJhZGl1czogNnB4OwogIC0tc2hhZG93OiAwIDFweCAzcHggcmdiYSgzMCwgOTAsIDE2OCwgMC4wOCk7Cn0KCi8qID09PT09PT09PT09PSAyLiDln7rnoYAgPT09PT09PT09PT09ICovCiogeyBib3gtc2l6aW5nOiBib3JkZXItYm94OyBtYXJnaW46IDA7IHBhZGRpbmc6IDA7IH0KaHRtbCB7IHNjcm9sbC1iZWhhdmlvcjogc21vb3RoOyB9CmJvZHkgewogIGZvbnQtZmFtaWx5OiB2YXIoLS1mb250LXNhbnMpOwogIGZvbnQtc2l6ZTogMTVweDsKICBsaW5lLWhlaWdodDogMS43NTsKICBjb2xvcjogdmFyKC0tdGV4dCk7CiAgYmFja2dyb3VuZDogdmFyKC0tYmcpOwogIC13ZWJraXQtZm9udC1zbW9vdGhpbmc6IGFudGlhbGlhc2VkOwp9CgovKiA9PT09PT09PT09PT0gMy4g5pW05L2T5biD5bGAOuW3puS+p+ebruW9lSArIOWPs+S+p+ato+aWhyA9PT09PT09PT09PT0gKi8KLmxheW91dCB7IGRpc3BsYXk6IGZsZXg7IG1heC13aWR0aDogY2FsYyh2YXIoLS1jb250ZW50LXdpZHRoKSArIHZhcigtLXRvYy13aWR0aCkgKyA4MHB4KTsgbWFyZ2luOiAwIGF1dG87IH0KCi50b2MgewogIHdpZHRoOiB2YXIoLS10b2Mtd2lkdGgpOwogIGZsZXgtc2hyaW5rOiAwOwogIHBhZGRpbmc6IDMycHggMjBweCAzMnB4IDI4cHg7CiAgcG9zaXRpb246IHN0aWNreTsKICB0b3A6IDA7CiAgaGVpZ2h0OiAxMDB2aDsKICBvdmVyZmxvdy15OiBhdXRvOwogIGJvcmRlci1yaWdodDogMXB4IHNvbGlkIHZhcigtLWJvcmRlcik7CiAgYmFja2dyb3VuZDogdmFyKC0tc3VyZmFjZSk7Cn0KLnRvYy10aXRsZSB7CiAgZm9udC1zaXplOiAxM3B4OyBmb250LXdlaWdodDogNzAwOyBjb2xvcjogdmFyKC0tcHJpbWFyeS1kYXJrKTsKICBsZXR0ZXItc3BhY2luZzogMXB4OyBwYWRkaW5nLWJvdHRvbTogMTBweDsgbWFyZ2luLWJvdHRvbTogMTJweDsKICBib3JkZXItYm90dG9tOiAycHggc29saWQgdmFyKC0tcHJpbWFyeS1saWdodCk7Cn0KLnRvYyB1bCB7IGxpc3Qtc3R5bGU6IG5vbmU7IH0KLnRvYyBhIHsKICBkaXNwbGF5OiBibG9jazsgcGFkZGluZzogNXB4IDEwcHg7IG1hcmdpbjogMnB4IDA7CiAgZm9udC1zaXplOiAxMy41cHg7IGNvbG9yOiB2YXIoLS10ZXh0LXNlY29uZGFyeSk7CiAgdGV4dC1kZWNvcmF0aW9uOiBub25lOyBib3JkZXItcmFkaXVzOiA0cHg7CiAgYm9yZGVyLWxlZnQ6IDNweCBzb2xpZCB0cmFuc3BhcmVudDsgbGluZS1oZWlnaHQ6IDEuNTsKfQoudG9jIGE6aG92ZXIgeyBjb2xvcjogdmFyKC0tcHJpbWFyeSk7IGJhY2tncm91bmQ6IHZhcigtLXByaW1hcnktbGlnaHQpOyB9Ci50b2MgYS5hY3RpdmUgeyBjb2xvcjogdmFyKC0tcHJpbWFyeS1kYXJrKTsgYmFja2dyb3VuZDogdmFyKC0tcHJpbWFyeS1saWdodCk7IGJvcmRlci1sZWZ0LWNvbG9yOiB2YXIoLS1wcmltYXJ5KTsgZm9udC13ZWlnaHQ6IDYwMDsgfQoudG9jIC5sdjIgeyBwYWRkaW5nLWxlZnQ6IDIycHg7IH0KLnRvYyAubHYzIHsgcGFkZGluZy1sZWZ0OiAzOHB4OyBmb250LXNpemU6IDEyLjVweDsgfQoKLmNvbnRlbnQgewogIGZsZXg6IDE7IG1pbi13aWR0aDogMDsKICBwYWRkaW5nOiA0OHB4IDU2cHggODBweDsKfQouY29udGVudC1pbm5lciB7CiAgbWF4LXdpZHRoOiB2YXIoLS1jb250ZW50LXdpZHRoKTsgbWFyZ2luOiAwIGF1dG87CiAgYmFja2dyb3VuZDogdmFyKC0tc3VyZmFjZSk7IHBhZGRpbmc6IDQ4cHggNTZweDsKICBib3JkZXItcmFkaXVzOiAxMHB4OyBib3gtc2hhZG93OiB2YXIoLS1zaGFkb3cpOwp9CgovKiA9PT09PT09PT09PT0gMy41IOWwgemdoiBIZXJvKOWPr+mAiee7hOS7tiznlKjkuo7ln7norq3mnZDmlpkv5oql5ZGK5byA56+HO+a1heiTneW6lem7keWtlykgPT09PT09PT09PT09ICovCi5oZXJvIHsKICBiYWNrZ3JvdW5kOiB2YXIoLS1wcmltYXJ5LWxpZ2h0KTsKICBjb2xvcjogIzFhMWExYTsgYm9yZGVyOiAxcHggc29saWQgI2M5ZGNmMjsgYm9yZGVyLXJhZGl1czogMTBweDsgcGFkZGluZzogMzZweCA0MHB4OyBtYXJnaW4tYm90dG9tOiAyOHB4OwogIGJveC1zaGFkb3c6IDAgMnB4IDEwcHggcmdiYSgzMCwgOTAsIDE2OCwgMC4xMCk7Cn0KLmhlcm8gLmhlcm8tYmFkZ2UgewogIGRpc3BsYXk6IGlubGluZS1ibG9jazsgYmFja2dyb3VuZDogI2ZmZjsgYm9yZGVyOiAxcHggc29saWQgdmFyKC0tcHJpbWFyeSk7IGNvbG9yOiB2YXIoLS1wcmltYXJ5LWRhcmspOwogIGJvcmRlci1yYWRpdXM6IDIwcHg7IHBhZGRpbmc6IDNweCAxNHB4OyBmb250LXNpemU6IDEycHg7IG1hcmdpbi1ib3R0b206IDE0cHg7Cn0KLmhlcm8gaDEgeyBjb2xvcjogIzFhMWExYTsgYm9yZGVyLWJvdHRvbTogbm9uZTsgcGFkZGluZy1ib3R0b206IDA7IG1hcmdpbjogMCAwIDEwcHg7IH0KLmhlcm8gcCB7IGNvbG9yOiAjMzMzOyBmb250LXNpemU6IDE1cHg7IGxpbmUtaGVpZ2h0OiAxLjg7IG1heC13aWR0aDogNzIwcHg7IG1hcmdpbjogMDsgfQouaGVybyAuaGVyby10YWdzIHsgbWFyZ2luLXRvcDogMThweDsgZGlzcGxheTogZmxleDsgZmxleC13cmFwOiB3cmFwOyBnYXA6IDhweDsgfQouaGVybyAuaGVyby10YWdzIHNwYW4gewogIGJhY2tncm91bmQ6ICNmZmY7IGJvcmRlcjogMXB4IHNvbGlkIHJnYmEoMzAsIDkwLCAxNjgsIDAuMzUpOwogIHBhZGRpbmc6IDNweCAxMnB4OyBib3JkZXItcmFkaXVzOiAxNnB4OyBmb250LXNpemU6IDEyLjVweDsgY29sb3I6ICMxYTFhMWE7Cn0KCi8qID09PT09PT09PT09PSAzLjYg5Y2h54mH572R5qC8KOWPr+mAiSznlKjkuo7lubbliJfkv6Hmga/lnZcv5YWs5Y+45qGI5L6LKSA9PT09PT09PT09PT0gKi8KLmNhcmQtZ3JpZCB7IGRpc3BsYXk6IGdyaWQ7IGdyaWQtdGVtcGxhdGUtY29sdW1uczogcmVwZWF0KGF1dG8tZmlsbCwgbWlubWF4KDMwMHB4LCAxZnIpKTsgZ2FwOiAxNHB4OyBtYXJnaW46IDE0cHggMDsgfQouY2FyZC1ncmlkIC5ncmlkLWNhcmQgewogIGJhY2tncm91bmQ6IHZhcigtLXN1cmZhY2UpOyBib3JkZXI6IDFweCBzb2xpZCB2YXIoLS1ib3JkZXIpOyBib3JkZXItcmFkaXVzOiB2YXIoLS1yYWRpdXMpOwogIG92ZXJmbG93OiBoaWRkZW47IGJveC1zaGFkb3c6IHZhcigtLXNoYWRvdyk7Cn0KLmdyaWQtY2FyZCAuZ2MtaGVhZCB7IHBhZGRpbmc6IDEwcHggMTZweDsgZm9udC13ZWlnaHQ6IDcwMDsgZm9udC1zaXplOiAxNC41cHg7IGJvcmRlci1ib3R0b206IDFweCBzb2xpZCB2YXIoLS1ib3JkZXIpOyB9Ci5ncmlkLWNhcmQgLmdjLWJvZHkgeyBwYWRkaW5nOiAxMnB4IDE2cHg7IGZvbnQtc2l6ZTogMTMuNXB4OyBjb2xvcjogdmFyKC0tdGV4dCk7IH0KLmdyaWQtY2FyZCAuZ2MtYm9keSB1bCB7IHBhZGRpbmctbGVmdDogMThweDsgbWFyZ2luOiAwOyB9Ci5ncmlkLWNhcmQgLmdjLWJvZHkgbGkgeyBtYXJnaW46IDVweCAwOyB9Ci5ncmlkLWNhcmQgLmdjLWJvZHkgbGkgc3Ryb25nIHsgY29sb3I6IHZhcigtLXByaW1hcnktZGFyayk7IH0KQG1lZGlhIChtYXgtd2lkdGg6IDcwMHB4KSB7IC5jYXJkLWdyaWQgeyBncmlkLXRlbXBsYXRlLWNvbHVtbnM6IDFmcjsgfSB9CgovKiA9PT09PT09PT09PT0gNC4g5ZCE57qn5qCH6aKYKOe7n+S4gOWtl+S9k+S4juWtl+WPt+inhOiMgykgPT09PT09PT09PT09ICovCi5jb250ZW50IGgxLCAuY29udGVudCBoMiwgLmNvbnRlbnQgaDMsIC5jb250ZW50IGg0LCAuY29udGVudCBoNSwgLmNvbnRlbnQgaDYgewogIGZvbnQtZmFtaWx5OiB2YXIoLS1mb250LXNhbnMpOyBmb250LXdlaWdodDogNzAwOyBjb2xvcjogdmFyKC0tcHJpbWFyeS1kYXJrKTsKICBsaW5lLWhlaWdodDogMS40OyBzY3JvbGwtbWFyZ2luLXRvcDogMjRweDsKfQouY29udGVudCBoMSB7IGZvbnQtc2l6ZTogMjZweDsgcGFkZGluZy1ib3R0b206IDE0cHg7IG1hcmdpbjogMCAwIDMwcHg7IGJvcmRlci1ib3R0b206IDNweCBzb2xpZCB2YXIoLS1wcmltYXJ5KTsgfQouY29udGVudCBoMiB7IGZvbnQtc2l6ZTogMjFweDsgbWFyZ2luOiA0MHB4IDAgMTRweDsgcGFkZGluZy1sZWZ0OiAxMnB4OyBib3JkZXItbGVmdDogNHB4IHNvbGlkIHZhcigtLXByaW1hcnkpOyB9Ci5jb250ZW50IGgzIHsgZm9udC1zaXplOiAxN3B4OyBjb2xvcjogdmFyKC0tcHJpbWFyeSk7IG1hcmdpbjogMjhweCAwIDEwcHg7IH0KLmNvbnRlbnQgaDQgeyBmb250LXNpemU6IDE1cHg7IGNvbG9yOiB2YXIoLS1wcmltYXJ5KTsgbWFyZ2luOiAyMnB4IDAgOHB4OyB9Ci5jb250ZW50IGg1IHsgZm9udC1zaXplOiAxNHB4OyBjb2xvcjogdmFyKC0tdGV4dCk7IG1hcmdpbjogMThweCAwIDZweDsgfQouY29udGVudCBoNiB7IGZvbnQtc2l6ZTogMTNweDsgY29sb3I6IHZhcigtLXRleHQtc2Vjb25kYXJ5KTsgbWFyZ2luOiAxNnB4IDAgNnB4OyBsZXR0ZXItc3BhY2luZzogMC41cHg7IH0KCi8qID09PT09PT09PT09PSA1LiDmraPmloflhYPntKAgPT09PT09PT09PT09ICovCi5jb250ZW50IHAgeyBtYXJnaW46IDAgMCAxNHB4OyB9Ci5jb250ZW50IHN0cm9uZyB7IGNvbG9yOiB2YXIoLS1wcmltYXJ5LWRhcmspOyBmb250LXdlaWdodDogNzAwOyB9Ci5jb250ZW50IGEgeyBjb2xvcjogdmFyKC0tcHJpbWFyeSk7IHRleHQtZGVjb3JhdGlvbjogbm9uZTsgYm9yZGVyLWJvdHRvbTogMXB4IHNvbGlkIHZhcigtLXByaW1hcnktbGlnaHQpOyB9Ci5jb250ZW50IGE6aG92ZXIgeyBjb2xvcjogdmFyKC0tYWNjZW50KTsgYm9yZGVyLWJvdHRvbS1jb2xvcjogdmFyKC0tYWNjZW50KTsgfQouY29udGVudCBociB7IGJvcmRlcjogbm9uZTsgYm9yZGVyLXRvcDogMXB4IHNvbGlkIHZhcigtLWJvcmRlcik7IG1hcmdpbjogMzBweCAwOyB9CgouY29udGVudCB1bCwgLmNvbnRlbnQgb2wgeyBtYXJnaW46IDAgMCAxNHB4OyBwYWRkaW5nLWxlZnQ6IDI2cHg7IH0KLmNvbnRlbnQgbGkgeyBtYXJnaW46IDRweCAwOyB9Ci5jb250ZW50IGxpOjptYXJrZXIgeyBjb2xvcjogdmFyKC0tcHJpbWFyeSk7IH0KCi5jb250ZW50IGJsb2NrcXVvdGUgewogIG1hcmdpbjogMTZweCAwOyBwYWRkaW5nOiAxMnB4IDE4cHg7CiAgYm9yZGVyLWxlZnQ6IDRweCBzb2xpZCB2YXIoLS1wcmltYXJ5KTsKICBiYWNrZ3JvdW5kOiB2YXIoLS1wcmltYXJ5LWxpZ2h0KTsKICBib3JkZXItcmFkaXVzOiAwIHZhcigtLXJhZGl1cykgdmFyKC0tcmFkaXVzKSAwOwogIGNvbG9yOiB2YXIoLS10ZXh0KTsKfQouY29udGVudCBibG9ja3F1b3RlIHAgeyBtYXJnaW46IDA7IH0KCi5jb250ZW50IGltZyB7IG1heC13aWR0aDogMTAwJTsgaGVpZ2h0OiBhdXRvOyBib3JkZXItcmFkaXVzOiB2YXIoLS1yYWRpdXMpOyBib3JkZXI6IDFweCBzb2xpZCB2YXIoLS1ib3JkZXIpOyBtYXJnaW46IDEwcHggMDsgfQoKLyog5Luj56CBOuihjOWGheS7o+eggSAqLwouY29udGVudCBjb2RlOm5vdChwcmUgY29kZSkgewogIGZvbnQtZmFtaWx5OiB2YXIoLS1mb250LW1vbm8pOyBmb250LXNpemU6IDEzcHg7CiAgYmFja2dyb3VuZDogdmFyKC0tcHJpbWFyeS1saWdodCk7IGNvbG9yOiB2YXIoLS1wcmltYXJ5LWRhcmspOwogIHBhZGRpbmc6IDJweCA2cHg7IGJvcmRlci1yYWRpdXM6IDRweDsKfQovKiDku6PnoIHlnZcgKi8KLmNvbnRlbnQgcHJlIHsKICBmb250LWZhbWlseTogdmFyKC0tZm9udC1tb25vKTsgZm9udC1zaXplOiAxM3B4OyBsaW5lLWhlaWdodDogMS43OwogIGJhY2tncm91bmQ6IHZhcigtLWNvZGUtYmcpOyBib3JkZXI6IDFweCBzb2xpZCB2YXIoLS1ib3JkZXIpOwogIGJvcmRlci1sZWZ0OiAzcHggc29saWQgdmFyKC0tcHJpbWFyeSk7CiAgYm9yZGVyLXJhZGl1czogdmFyKC0tcmFkaXVzKTsgcGFkZGluZzogMTZweCAxOHB4OwogIG1hcmdpbjogMTZweCAwOyBvdmVyZmxvdy14OiBhdXRvOwp9Ci5jb250ZW50IHByZSBjb2RlIHsgYmFja2dyb3VuZDogbm9uZTsgcGFkZGluZzogMDsgY29sb3I6IHZhcigtLXRleHQpOyBmb250LXNpemU6IGluaGVyaXQ7IH0KCi8qID09PT09PT09PT09PSA2LiDooajmoLwo57uf5LiA5rex6JOd6KGo5aS0ICsg6ZqU6KGM5Lqk5pu/KSA9PT09PT09PT09PT0gKi8KLmNvbnRlbnQgLnRhYmxlLXdyYXAgeyBvdmVyZmxvdy14OiBhdXRvOyBtYXJnaW46IDE2cHggMDsgYm9yZGVyLXJhZGl1czogdmFyKC0tcmFkaXVzKTsgYm9yZGVyOiAxcHggc29saWQgdmFyKC0tYm9yZGVyKTsgYm94LXNoYWRvdzogdmFyKC0tc2hhZG93KTsgfQouY29udGVudCB0YWJsZSB7IHdpZHRoOiAxMDAlOyBib3JkZXItY29sbGFwc2U6IGNvbGxhcHNlOyBmb250LXNpemU6IDE0cHg7IG1pbi13aWR0aDogNTIwcHg7IH0KLmNvbnRlbnQgdGhlYWQgdGggewogIGJhY2tncm91bmQ6IHZhcigtLXByaW1hcnktZGFyayk7IGNvbG9yOiAjZmZmZmZmOwogIGZvbnQtd2VpZ2h0OiA2MDA7IHRleHQtYWxpZ246IGxlZnQ7IHBhZGRpbmc6IDEwcHggMTRweDsKICBib3JkZXI6IDFweCBzb2xpZCB2YXIoLS1wcmltYXJ5LWRhcmspOyB3aGl0ZS1zcGFjZTogbm93cmFwOwp9Ci5jb250ZW50IHRib2R5IHRkIHsKICBwYWRkaW5nOiA5cHggMTRweDsgYm9yZGVyOiAxcHggc29saWQgdmFyKC0tYm9yZGVyKTsgdmVydGljYWwtYWxpZ246IHRvcDsKfQouY29udGVudCB0Ym9keSB0cjpudGgtY2hpbGQoZXZlbikgeyBiYWNrZ3JvdW5kOiB2YXIoLS1wcmltYXJ5LWxpZ2h0KTsgfQouY29udGVudCB0Ym9keSB0cjpob3ZlciB7IGJhY2tncm91bmQ6ICNkY2U5Zjc7IH0KCi8qID09PT09PT09PT09PSA3LiDmj5DnpLrmoYYoY2FsbG91dCkgPT09PT09PT09PT09ICovCi5jYWxsb3V0IHsgZGlzcGxheTogZmxleDsgZ2FwOiAxMHB4OyBtYXJnaW46IDE2cHggMDsgcGFkZGluZzogMTJweCAxNnB4OyBib3JkZXItcmFkaXVzOiB2YXIoLS1yYWRpdXMpOyBib3JkZXI6IDFweCBzb2xpZDsgZm9udC1zaXplOiAxNHB4OyB9Ci5jYWxsb3V0IC5pY28geyBmb250LXdlaWdodDogNzAwOyBmbGV4LXNocmluazogMDsgfQouY2FsbG91dCBwIHsgbWFyZ2luOiAwOyB9Ci5jYWxsb3V0Lm5vdGUgIHsgYmFja2dyb3VuZDogdmFyKC0tcHJpbWFyeS1saWdodCk7IGJvcmRlci1jb2xvcjogdmFyKC0tcHJpbWFyeSk7IGNvbG9yOiB2YXIoLS1wcmltYXJ5LWRhcmspOyB9Ci5jYWxsb3V0LnRpcCAgIHsgYmFja2dyb3VuZDogI2YwZmFmMzsgYm9yZGVyLWNvbG9yOiB2YXIoLS1zdWNjZXNzKTsgY29sb3I6IHZhcigtLXN1Y2Nlc3MpOyB9Ci5jYWxsb3V0Lndhcm4gIHsgYmFja2dyb3VuZDogI2ZkZjZlYzsgYm9yZGVyLWNvbG9yOiB2YXIoLS13YXJuaW5nKTsgY29sb3I6IHZhcigtLXdhcm5pbmcpOyB9Ci5jYWxsb3V0LmRhbmdlcnsgYmFja2dyb3VuZDogI2ZkZjFmMTsgYm9yZGVyLWNvbG9yOiB2YXIoLS1kYW5nZXIpOyBjb2xvcjogdmFyKC0tZGFuZ2VyKTsgfQoKLyogPT09PT09PT09PT09IDcuNSDlhoXogZTmoIfnrb4gdGFnKOaVsOaNrue7k+aehC/lnLrmma/moIfms6gpID09PT09PT09PT09PSAqLwovKiDnlKjkuo7kv53nlZnljp/ntKDmnZDkuK3nmoTmoIfnrb7nsbvkv6Hmga8o5aaC5pWw5o2u57uT5p6E5ZCNIFN0cmluZy9IYXNoL1pTZXTjgIHnirbmgIHmoIforrDnrYkpICovCi50YWcgewogIGRpc3BsYXk6IGlubGluZS1ibG9jazsgcGFkZGluZzogMXB4IDhweDsgbWFyZ2luOiAwIDNweCAycHggMDsKICBmb250LXNpemU6IDEycHg7IGZvbnQtd2VpZ2h0OiA2MDA7IGxpbmUtaGVpZ2h0OiAxLjc7CiAgYm9yZGVyLXJhZGl1czogNHB4OyBib3JkZXI6IDFweCBzb2xpZCB0cmFuc3BhcmVudDsKICB3aGl0ZS1zcGFjZTogbm93cmFwOyB2ZXJ0aWNhbC1hbGlnbjogbWlkZGxlOwp9Ci50YWcucmVkICAgIHsgYmFja2dyb3VuZDogI2ZkZWNlYTsgY29sb3I6ICNjNTMwMzA7IGJvcmRlci1jb2xvcjogI2YyYzJjMDsgfQoudGFnLmJsdWUgICB7IGJhY2tncm91bmQ6ICNlOGYwZmE7IGNvbG9yOiAjMWU1YWE4OyBib3JkZXItY29sb3I6ICNjM2Q2ZWM7IH0KLnRhZy5ncmVlbiAgeyBiYWNrZ3JvdW5kOiAjZjBmYWYzOyBjb2xvcjogIzJmODU1YTsgYm9yZGVyLWNvbG9yOiAjYmZlM2NjOyB9Ci50YWcueWVsbG93IHsgYmFja2dyb3VuZDogI2ZkZjZlYzsgY29sb3I6ICNiNzc5MWY7IGJvcmRlci1jb2xvcjogI2VlZDlhOTsgfQoudGFnLnB1cnBsZSB7IGJhY2tncm91bmQ6ICNmM2VmZmM7IGNvbG9yOiAjNmI0NmMxOyBib3JkZXItY29sb3I6ICNkOGNjZjA7IH0KLnRhZy5ncmF5ICAgeyBiYWNrZ3JvdW5kOiAjZjFmM2Y1OyBjb2xvcjogIzRhNTU2ODsgYm9yZGVyLWNvbG9yOiAjZDVkYWUwOyB9CgovKiDmoIfnrb7ooYw65aSa5Liq5qCH562+5o6S5LiA6KGMLOmAmuW4uOi3n+WcqOagh+mimOaIluauteiQveS4i+aWuSAqLwouc2MtdGFncyB7IG1hcmdpbjogMnB4IDAgMTBweDsgfQoKLyogPT09PT09PT09PT09IDcuNiDliIblsYLmnrbmnoTlm74gYXJjaC1jb21wbGV4KOaLk+aJkee7k+aehCzljp/moLfkv53nlZkpID09PT09PT09PT09PSAqLwovKiDnlKjkuo4gSFRNTCDmupDntKDmnZDkuK3nmoTliIblsYLmnrbmnoTlm74o5a6i5oi356uv5bGCIOKGkiDmjqXlhaXlsYIg4oaSIOS4muWKoeWxgiDihpIg5a2Y5YKo5bGCIOKApinjgIIKICAg6L2s5o2i5pe25L+d55WZ5Y6f5Zu+5YWo6YOo6IqC54K55LiO6L+e5o6l6K+05piOLOS7heWll+eUqOacrOaooeadv+agt+W8j+e7n+S4gOWkluinguOAgiAqLwouYXJjaC1jb21wbGV4IHsKICBtYXJnaW46IDE2cHggMDsgcGFkZGluZzogMTZweCAxOHB4OwogIGJhY2tncm91bmQ6IHZhcigtLWJnKTsgYm9yZGVyOiAxcHggc29saWQgdmFyKC0tYm9yZGVyKTsKICBib3JkZXItcmFkaXVzOiB2YXIoLS1yYWRpdXMpOwp9Ci5hcmNoLWxheWVyIHsgZGlzcGxheTogZmxleDsgYWxpZ24taXRlbXM6IHN0cmV0Y2g7IGdhcDogMTBweDsgZmxleC13cmFwOiB3cmFwOyBwYWRkaW5nOiA3cHggMDsgfQouYXJjaC1sYWJlbCB7CiAgZmxleC1zaHJpbms6IDA7IG1pbi13aWR0aDogMTE4cHg7CiAgZm9udC1zaXplOiAxM3B4OyBmb250LXdlaWdodDogNzAwOyBjb2xvcjogdmFyKC0tcHJpbWFyeS1kYXJrKTsKICB0ZXh0LWFsaWduOiByaWdodDsgcGFkZGluZzogOHB4IDEycHggOHB4IDA7IGxpbmUtaGVpZ2h0OiAxLjU7Cn0KLmFyY2gtbGFiZWwgc21hbGwgeyBkaXNwbGF5OiBibG9jazsgZm9udC13ZWlnaHQ6IDQwMDsgZm9udC1zaXplOiAxMS41cHg7IGNvbG9yOiB2YXIoLS10ZXh0LXNlY29uZGFyeSk7IH0KLmFyY2gtbm9kZXMgeyBkaXNwbGF5OiBmbGV4OyBmbGV4LXdyYXA6IHdyYXA7IGdhcDogOHB4OyBmbGV4OiAxOyBhbGlnbi1jb250ZW50OiBmbGV4LXN0YXJ0OyB9Ci5hcmNoLW5vZGUgewogIHBhZGRpbmc6IDdweCAxMnB4OyBmb250LXNpemU6IDEzcHg7IGxpbmUtaGVpZ2h0OiAxLjU7CiAgYm9yZGVyLXJhZGl1czogNnB4OyBib3JkZXI6IDFweCBzb2xpZCB2YXIoLS1ib3JkZXIpOwogIGJhY2tncm91bmQ6IHZhcigtLXN1cmZhY2UpOyBjb2xvcjogdmFyKC0tdGV4dCk7Cn0KLmFyY2gtbm9kZSBzbWFsbCB7IGRpc3BsYXk6IGJsb2NrOyBmb250LXNpemU6IDExcHg7IGNvbG9yOiB2YXIoLS10ZXh0LXNlY29uZGFyeSk7IH0KLyog5ZCE5bGC6K+t5LmJ6YWN6ImyKOWvueW6lOaooeadv+eKtuaAgeiJsizkuI3lvJXlhaXmlrDoibLlgLwpICovCi5hcmNoLW5vZGUubi1jbGllbnQgIHsgYmFja2dyb3VuZDogdmFyKC0tcHJpbWFyeS1saWdodCk7IGJvcmRlci1jb2xvcjogI2I5Y2ZlODsgY29sb3I6IHZhcigtLXByaW1hcnktZGFyayk7IH0KLmFyY2gtbm9kZS5uLWFjY2VzcyAgeyBiYWNrZ3JvdW5kOiAjZTNlZGY4OyBib3JkZXItY29sb3I6ICNhOWM1ZTQ7IGNvbG9yOiB2YXIoLS1wcmltYXJ5LWRhcmspOyB9Ci5hcmNoLW5vZGUubi1zZXJ2aWNlIHsgYmFja2dyb3VuZDogdmFyKC0tcHJpbWFyeS1saWdodCk7IGJvcmRlci1jb2xvcjogIzlmYmNlMDsgY29sb3I6IHZhcigtLXByaW1hcnktZGFyayk7IH0KLmFyY2gtbm9kZS5uLXJlZGlzICAgeyBiYWNrZ3JvdW5kOiAjZmRlY2VhOyBib3JkZXItY29sb3I6ICNmMmMyYzA7IGNvbG9yOiAjYzUzMDMwOyB9Ci5hcmNoLW5vZGUubi1teXNxbCAgIHsgYmFja2dyb3VuZDogI2YwZmFmMzsgYm9yZGVyLWNvbG9yOiAjYmZlM2NjOyBjb2xvcjogIzJmODU1YTsgfQouYXJjaC1ub2RlLm4tZmxvdyAgICB7IGJhY2tncm91bmQ6ICNmZGY2ZWM7IGJvcmRlci1jb2xvcjogI2VlZDlhOTsgY29sb3I6ICNiNzc5MWY7IH0KLmFyY2gtbm9kZS5uLW1vbml0b3IgeyBiYWNrZ3JvdW5kOiAjZjFmM2Y1OyBib3JkZXItY29sb3I6ICNkNWRhZTA7IGNvbG9yOiAjNGE1NTY4OyB9Ci5hcmNoLWhpZ2hsaWdodCB7CiAgYmFja2dyb3VuZDogI2ZmZjVmNDsgYm9yZGVyOiAxcHggZGFzaGVkICNmMmMyYzA7CiAgYm9yZGVyLXJhZGl1czogdmFyKC0tcmFkaXVzKTsgcGFkZGluZzogNHB4IDEwcHg7IG1hcmdpbjogMnB4IDA7Cn0KLmFyY2gtYXJyb3cgeyB0ZXh0LWFsaWduOiBjZW50ZXI7IGNvbG9yOiB2YXIoLS10ZXh0LXNlY29uZGFyeSk7IGZvbnQtc2l6ZTogMTNweDsgbGluZS1oZWlnaHQ6IDE7IHBhZGRpbmc6IDJweCAwIDZweDsgfQouYXJjaC1hcnJvdy1pbmxpbmUgeyBjb2xvcjogdmFyKC0tdGV4dC1zZWNvbmRhcnkpOyBmb250LXNpemU6IDEycHg7IHBhZGRpbmc6IDAgMnB4OyB9CkBtZWRpYSAobWF4LXdpZHRoOiA3MDBweCkgewogIC5hcmNoLWxhYmVsIHsgbWluLXdpZHRoOiAwOyB3aWR0aDogMTAwJTsgdGV4dC1hbGlnbjogbGVmdDsgcGFkZGluZzogNHB4IDA7IH0KICAuYXJjaC1sYXllciB7IGFsaWduLWl0ZW1zOiBmbGV4LXN0YXJ0OyB9Cn0KCi8qID09PT09PT09PT09PSA3Ljcg5Zu+6KGo5a655ZmoKG1lcm1haWQgLyDlhoXogZQgU1ZHLOWOn+agt+a4suafkykgPT09PT09PT09PT09ICovCi8qIG1lcm1haWQ65qih5p2/5YaF572uIENETiDohJrmnKwsPGRpdiBjbGFzcz0ibWVybWFpZC1jYXJkIj48ZGl2IGNsYXNzPSJtZXJtYWlkIj7igKbmupDnoIHigKY8L2Rpdj48L2Rpdj4g6Ieq5Yqo5riy5p+TOwogICDlhoXogZQgU1ZHOuebtOaOpeaUvuWFpeato+aWhyzmraTop4TliJnkv53or4Hlhbboh6rpgILlupTlrr3luqbjgIIgKi8KLm1lcm1haWQtY2FyZCB7CiAgbWFyZ2luOiAxNnB4IDA7IHBhZGRpbmc6IDE4cHggMTJweDsKICBiYWNrZ3JvdW5kOiB2YXIoLS1zdXJmYWNlKTsgYm9yZGVyOiAxcHggc29saWQgdmFyKC0tYm9yZGVyKTsKICBib3JkZXItcmFkaXVzOiB2YXIoLS1yYWRpdXMpOyBib3gtc2hhZG93OiB2YXIoLS1zaGFkb3cpOwogIG92ZXJmbG93LXg6IGF1dG87IHRleHQtYWxpZ246IGNlbnRlcjsKfQoubWVybWFpZC1jYXJkIC5tZXJtYWlkIHsgZGlzcGxheTogZmxleDsganVzdGlmeS1jb250ZW50OiBjZW50ZXI7IH0KLm1lcm1haWQtY2FyZCBzdmcgeyBtYXgtd2lkdGg6IDEwMCU7IGhlaWdodDogYXV0bzsgfQouY29udGVudCBzdmcgeyBtYXgtd2lkdGg6IDEwMCU7IGhlaWdodDogYXV0bzsgYm9yZGVyLXJhZGl1czogdmFyKC0tcmFkaXVzKTsgfQouZmlnLWNhcHRpb24geyBmb250LXNpemU6IDEyLjVweDsgY29sb3I6IHZhcigtLXRleHQtc2Vjb25kYXJ5KTsgdGV4dC1hbGlnbjogY2VudGVyOyBtYXJnaW4tdG9wOiA4cHg7IH0KCi8qID09PT09PT09PT09PSA4LiDpobXohJogPT09PT09PT09PT09ICovCi5mb290ZXIgewogIG1hcmdpbi10b3A6IDQwcHg7IHBhZGRpbmctdG9wOiAxNnB4OyBib3JkZXItdG9wOiAxcHggc29saWQgdmFyKC0tYm9yZGVyKTsKICBmb250LXNpemU6IDEyLjVweDsgY29sb3I6IHZhcigtLXRleHQtc2Vjb25kYXJ5KTsKICBkaXNwbGF5OiBmbGV4OyBqdXN0aWZ5LWNvbnRlbnQ6IHNwYWNlLWJldHdlZW47IGdhcDogMTJweDsgZmxleC13cmFwOiB3cmFwOwp9CgovKiA9PT09PT09PT09PT0gOS4g5ZON5bqU5byPKOenu+WKqOerr+ebruW9leaKmOWPoOS4uumhtumDqCkgPT09PT09PT09PT09ICovCkBtZWRpYSAobWF4LXdpZHRoOiA5NjBweCkgewogIC5sYXlvdXQgeyBmbGV4LWRpcmVjdGlvbjogY29sdW1uOyB9CiAgLnRvYyB7CiAgICBwb3NpdGlvbjogcmVsYXRpdmU7IHdpZHRoOiAxMDAlOyBoZWlnaHQ6IGF1dG87CiAgICBib3JkZXItcmlnaHQ6IG5vbmU7IGJvcmRlci1ib3R0b206IDFweCBzb2xpZCB2YXIoLS1ib3JkZXIpOwogICAgcGFkZGluZzogMTRweCAyMHB4OyBtYXgtaGVpZ2h0OiA0MHZoOyBvdmVyZmxvdy15OiBhdXRvOwogIH0KICAuY29udGVudCB7IHBhZGRpbmc6IDIwcHggMTZweCA2MHB4OyB9CiAgLmNvbnRlbnQtaW5uZXIgeyBwYWRkaW5nOiAyOHB4IDIycHg7IGJvcmRlci1yYWRpdXM6IDhweDsgfQp9CgovKiA9PT09PT09PT09PT0gMTAuIOaJk+WNsOagt+W8jyA9PT09PT09PT09PT0gKi8KQG1lZGlhIHByaW50IHsKICBib2R5IHsgYmFja2dyb3VuZDogI2ZmZjsgZm9udC1zaXplOiAxMnB0OyB9CiAgLnRvYyB7IGRpc3BsYXk6IG5vbmU7IH0KICAubGF5b3V0IHsgZGlzcGxheTogYmxvY2s7IG1heC13aWR0aDogbm9uZTsgfQogIC5jb250ZW50IHsgcGFkZGluZzogMDsgfQogIC5jb250ZW50LWlubmVyIHsgbWF4LXdpZHRoOiBub25lOyBwYWRkaW5nOiAwOyBib3gtc2hhZG93OiBub25lOyBib3JkZXItcmFkaXVzOiAwOyB9CiAgLmNvbnRlbnQgaDEsIC5jb250ZW50IGgyLCAuY29udGVudCBoMyB7IHBhZ2UtYnJlYWstYWZ0ZXI6IGF2b2lkOyB9CiAgLmNvbnRlbnQgdGFibGUsIC5jb250ZW50IHByZSwgLmNvbnRlbnQgaW1nIHsgcGFnZS1icmVhay1pbnNpZGU6IGF2b2lkOyB9CiAgLmNvbnRlbnQgYSB7IGNvbG9yOiB2YXIoLS1wcmltYXJ5LWRhcmspOyB0ZXh0LWRlY29yYXRpb246IG5vbmU7IGJvcmRlcjogbm9uZTsgfQp9Cjwvc3R5bGU+CjwvaGVhZD4KPGJvZHk+CjxkaXYgY2xhc3M9ImxheW91dCI+CiAgPCEtLSDnm67lvZU655Sx6ISa5pys6Ieq5Yqo55Sf5oiQLOatpOWuueWZqOS/neaMgeS4uuepuiAtLT4KICA8bmF2IGNsYXNzPSJ0b2MiIGlkPSJ0b2MiIGFyaWEtbGFiZWw9IuebruW9lSI+CiAgICA8ZGl2IGNsYXNzPSJ0b2MtdGl0bGUiPuebriDlvZU8L2Rpdj4KICAgIDx1bCBpZD0idG9jLWxpc3QiPjwvdWw+CiAgPC9uYXY+CgogIDwhLS0g5q2j5paHOuWwhue0oOadkOi9rOaNouWQjueahOWGheWuueaUvuWFpSAuY29udGVudC1pbm5lciDlhoUgLS0+CiAgPG1haW4gY2xhc3M9ImNvbnRlbnQiPgogICAgPGFydGljbGUgY2xhc3M9ImNvbnRlbnQtaW5uZXIiIGlkPSJhcnRpY2xlIj4KJSVDT05URU5UJSUKPC9hcnRpY2xlPgogIDwvbWFpbj4KPC9kaXY+Cgo8c2NyaXB0PgovKiDoh6rliqjnlJ/miJDnm67lvZU65omr5o+PICNhcnRpY2xlIOWGhSBoMS1oMyzms6jlhaXplJrngrnlubbmnoTlu7rlt6bkvqfnm67lvZUgKi8KKGZ1bmN0aW9uICgpIHsKICB2YXIgYXJ0aWNsZSA9IGRvY3VtZW50LmdldEVsZW1lbnRCeUlkKCdhcnRpY2xlJyk7CiAgdmFyIGxpc3QgPSBkb2N1bWVudC5nZXRFbGVtZW50QnlJZCgndG9jLWxpc3QnKTsKICBpZiAoIWFydGljbGUgfHwgIWxpc3QpIHJldHVybjsKCiAgdmFyIGhlYWRpbmdzID0gYXJ0aWNsZS5xdWVyeVNlbGVjdG9yQWxsKCdoMSwgaDIsIGgzJyk7CiAgdmFyIGl0ZW1zID0gW10sIGNvdW50ZXIgPSAwOwoKICBoZWFkaW5ncy5mb3JFYWNoKGZ1bmN0aW9uIChoLCBpKSB7CiAgICBpZiAoIWguaWQpIGguaWQgPSAnc2VjLScgKyBpOwogICAgdmFyIGx2ID0gaC50YWdOYW1lID09PSAnSDEnID8gMSA6IChoLnRhZ05hbWUgPT09ICdIMicgPyAyIDogMyk7CiAgICB2YXIgYSA9IGRvY3VtZW50LmNyZWF0ZUVsZW1lbnQoJ2EnKTsKICAgIGEuaHJlZiA9ICcjJyArIGguaWQ7CiAgICBhLnRleHRDb250ZW50ID0gaC50ZXh0Q29udGVudDsKICAgIGlmIChsdiA+IDEpIGEuY2xhc3NOYW1lID0gJ2x2JyArIGx2OwogICAgdmFyIGxpID0gZG9jdW1lbnQuY3JlYXRlRWxlbWVudCgnbGknKTsKICAgIGxpLmFwcGVuZENoaWxkKGEpOwogICAgbGlzdC5hcHBlbmRDaGlsZChsaSk7CiAgICBpdGVtcy5wdXNoKHsgZWw6IGxpLCBsaW5rOiBhLCBoZWFkaW5nOiBoIH0pOwogIH0pOwoKICAvKiDpmIXor7vmu5rliqjml7bpq5jkuq7lvZPliY3nq6DoioIgKi8KICBmdW5jdGlvbiBzZXRBY3RpdmUoaWQpIHsKICAgIGl0ZW1zLmZvckVhY2goZnVuY3Rpb24gKGl0KSB7CiAgICAgIHZhciBvbiA9IGl0LmhlYWRpbmcuaWQgPT09IGlkOwogICAgICBpdC5saW5rLmNsYXNzTGlzdC50b2dnbGUoJ2FjdGl2ZScsIG9uKTsKICAgICAgaWYgKG9uICYmIGl0Lmxpbmsuc2Nyb2xsSW50b1ZpZXcgJiYgbGlzdC5zY3JvbGxIZWlnaHQgPiBsaXN0LmNsaWVudEhlaWdodCkgewogICAgICAgIHRyeSB7IGl0Lmxpbmsuc2Nyb2xsSW50b1ZpZXcoeyBibG9jazogJ25lYXJlc3QnIH0pOyB9IGNhdGNoIChlKSB7fQogICAgICB9CiAgICB9KTsKICB9CiAgdmFyIGxhc3RJZCA9ICcnOwogIHdpbmRvdy5hZGRFdmVudExpc3RlbmVyKCdzY3JvbGwnLCBmdW5jdGlvbiAoKSB7CiAgICB2YXIgY3VyID0gJyc7CiAgICBpdGVtcy5mb3JFYWNoKGZ1bmN0aW9uIChpdCkgewogICAgICBpZiAoaXQuaGVhZGluZy5nZXRCb3VuZGluZ0NsaWVudFJlY3QoKS50b3AgPD0gODApIGN1ciA9IGl0LmhlYWRpbmcuaWQ7CiAgICB9KTsKICAgIGlmIChjdXIgIT09IGxhc3RJZCkgeyBsYXN0SWQgPSBjdXI7IHNldEFjdGl2ZShjdXIpOyB9CiAgfSwgeyBwYXNzaXZlOiB0cnVlIH0pOwogIHNldEFjdGl2ZShpdGVtcy5sZW5ndGggPyBpdGVtc1swXS5oZWFkaW5nLmlkIDogJycpOwp9KSgpOwo8L3NjcmlwdD4KPC9ib2R5Pgo8L2h0bWw+Cg==").decode("utf-8")


def _lf_env():
    """从本机 orchestrator .env 读 LANGFUSE_*（与 Portal _langfuse_conf 同源）。"""
    env = {}
    try:
        with open("/opt/agentstack/orchestrator/.env", encoding="utf-8") as f:
            for line in f:
                if "=" in line and line.strip().upper().startswith("LANGFUSE_"):
                    k, _, v = line.partition("=")
                    env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env


def _iso(ts):
    dt = datetime.datetime.fromtimestamp(int(ts), datetime.timezone.utc)
    return urllib.parse.quote(dt.strftime("%Y-%m-%dT%H:%M:%S.000000Z"))


def lf_window(start_ts, end_ts, env):
    """跑测窗口 Langfuse 聚合。v3.8：改直查观测节点 ClickHouse（default.observations）。

    原 v2 observations API 的 fromStartTime 过滤与 dual_write 数据不兼容（恒 0 行，
    2026-10-18 排障结论，与 Portal langfuse_window 同源修复）。口径：GENERATION 行
    usage_details 聚合 token；traces=去重链路数；延迟=GENERATION end-start（秒）。
    """
    try:
        ch_host = os.environ.get("LANGFUSE_CH_HOST", "192.0.2.13:8123")
        ch_user = os.environ.get("LANGFUSE_CH_USER", "clickhouse")
        ch_pass = _ch_password()
        ch_proj = os.environ.get("LANGFUSE_CH_PROJECT", "agentstack-main")
        agg = {"traces": 0, "latency_avg": None, "latency_max": None,
               "gen_count": 0, "prompt_tokens": 0, "completion_tokens": 0,
               "total_tokens": 0}
        s = datetime.datetime.fromtimestamp(int(start_ts), datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        e = datetime.datetime.fromtimestamp(int(end_ts), datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        w = "project_id='%s' AND start_time >= '%s' AND start_time <= '%s'" % (ch_proj, s, e)

        def ch(sql):
            body = (sql + " FORMAT TSVWithNames").encode()
            req = urllib.request.Request("http://%s/" % ch_host, data=body,
                headers={"X-ClickHouse-User": ch_user, "X-ClickHouse-Key": ch_pass,
                         "Content-Type": "text/plain; charset=utf-8"})
            with urllib.request.urlopen(req, timeout=10) as r:
                txt = r.read().decode()
            rows = [l.split("\t") for l in txt.strip().splitlines() if l]
            if len(rows) < 2:
                return []
            head = rows[0]
            return [dict(zip(head, row)) for row in rows[1:]]

        rows = ch("SELECT count() AS n, sum(usage_details['input']) AS pi, "
                  "sum(usage_details['output']) AS po, sum(usage_details['total']) AS pt "
                  "FROM default.observations WHERE type='GENERATION' AND %s" % w)
        if rows:
            r0 = rows[0]
            agg["gen_count"] = int(r0.get("n") or 0)
            agg["prompt_tokens"] = int(r0.get("pi") or 0)
            agg["completion_tokens"] = int(r0.get("po") or 0)
            agg["total_tokens"] = int(r0.get("pt") or 0)
        rows = ch("SELECT countDistinct(trace_id) AS n, "
                  "avg(dateDiff('ms', start_time, end_time)) AS la "
                  "FROM default.observations WHERE type='GENERATION' AND %s" % w)
        if rows:
            r0 = rows[0]
            agg["traces"] = int(r0.get("n") or 0)
            la = r0.get("la")
            if la not in (None, "", "nan", "\\N"):
                agg["latency_avg"] = round(float(la) / 1000.0, 1)
        return agg
    except Exception:
        return None


def prom_peaks(start_ts, end_ts):
    """跑测窗口四节点 CPU/内存峰值（query_range）。失败返回 {}。"""
    peaks = {}
    queries = {
        "cpu": "100 * (1 - avg by (instance) (rate(node_cpu_seconds_total{mode='idle'}[30s])))",
        "mem": "100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)",
    }
    for key, q in queries.items():
        try:
            qs = urllib.parse.quote(q, safe="")
            url = ("%s/api/v1/query_range?query=%s&start=%d&end=%d&step=5"
                   % (PROM_URL, qs, int(start_ts), int(end_ts)))
            with urllib.request.urlopen(url, timeout=15) as r:
                d = json.loads(r.read().decode())
            for s in (d.get("data", {}) or {}).get("result", []):
                ip = (s.get("metric") or {}).get("instance", "").split(":")[0]
                vals = [float(v[1]) for v in s.get("values", []) if v[1] != "NaN"]
                if not vals:
                    continue
                name = IP2NAME.get(ip, ip)
                peaks.setdefault(name, {})[key] = round(max(vals), 1)
        except Exception:
            continue
    return peaks


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;"))


# ---- v3.6：性能过程曲线（内联 SVG，零外链；各曲线按自身量纲归一化） ----
_SERIES_CFG = [(1, "节点 CPU%", "#1e5aa8", 100.0),
               (2, "编排器核", "#d97706", None),
               (3, "litellm 核", "#0f6e56", None),
               (4, "内存占用%", "#8878a8", 100.0)]


def _svg_curve(series):
    """perf_series → 内联 SVG 折线图。点数 <2 返回空串。"""
    pts = series.get("points") or []
    if len(pts) < 2:
        return ""
    W, H, L, R, T, B = 820, 210, 46, 12, 12, 24
    plot_w, plot_h = W - L - R, H - T - B
    tmax = max([p[0] or 0 for p in pts] + [1.0])
    # 每条曲线的量纲上限：固定 100 的百分比列直接用；核数列按观测峰值 ×1.25
    vmax = {}
    for idx, _, _, fixed in _SERIES_CFG:
        if fixed is not None:
            vmax[idx] = fixed
        else:
            obs = [p[idx] for p in pts if p[idx] is not None]
            vmax[idx] = max(max(obs) * 1.25, 0.5) if obs else None
    parts = ['<svg viewBox="0 0 %d %d" width="100%%" xmlns="http://www.w3.org/2000/svg" '
             'style="background:#ffffff;border:1px solid #d9e2ec;border-radius:6px">' % (W, H)]
    for frac in (0.25, 0.5, 0.75, 1.0):
        y = T + plot_h * (1 - frac)
        parts.append('<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="#e8edf3" stroke-width="0.5"/>'
                     % (L, y, W - R, y))
        parts.append('<text x="%d" y="%.1f" font-size="10" fill="#6b7280" '
                     'dominant-baseline="central" text-anchor="end">%d%%</text>' % (L - 4, y, frac * 100))
    legend = []
    for idx, label, color, _ in _SERIES_CFG:
        if vmax.get(idx) is None:
            continue
        d = []
        for p in pts:
            v = p[idx]
            if v is None:
                continue
            x = L + plot_w * ((p[0] or 0) / tmax)
            y = T + plot_h * (1 - max(0.0, min(v / vmax[idx], 1.0)))
            d.append("%s%.1f %.1f" % ("M" if not d else "L", x, y))
        if d:
            parts.append('<path d="%s" fill="none" stroke="%s" stroke-width="1.6" '
                         'stroke-linejoin="round"/>' % (" ".join(d), color))
            legend.append('<span style="color:%s">■</span> %s' % (color, label))
    parts.append('<text x="%d" y="%d" font-size="10" fill="#6b7280">0s</text>' % (L, H - 8))
    parts.append('<text x="%d" y="%d" font-size="10" fill="#6b7280" text-anchor="end">%.0fs</text>'
                 % (W - R, H - 8, tmax))
    parts.append('</svg>')
    cap = ('<div class="fig-caption">采样间隔 %ss · %d 个采样点 · 核数曲线按各自身量纲归一化'
           '（观测峰值 = 顶格，顶部留 25%% 余量）</div>'
           % (series.get("interval", 1.0), len(pts)))
    return ('<div style="margin:10px 0">' + "".join(parts) +
            '<div style="font-size:12.5px;color:#4a5568;margin-top:4px">'
            + " ".join(legend) + "</div>" + cap + "</div>")


def _tokens_in_window(start_ts, end_ts, conf):
    a = lf_window(start_ts, end_ts, conf)
    return a


def build_content(rep, env):
    """渲染报告正文（%%CONTENT%% 内）。"""
    suite = esc(rep.get("suite", "-"))
    started = esc(rep.get("started", "-"))
    wall = rep.get("wall_sec", 0)
    conc = rep.get("conc", 1)
    npass, total = rep.get("pass", 0), rep.get("total", 0)
    t_start = rep.get("t_start")
    results = rep.get("results", [])
    t_end = None
    if t_start:
        t_end = t_start + wall
        # 留出 Langfuse 入库延迟再查询
        wait = (t_end + LF_WAIT) - time.time()
        if wait > 0:
            time.sleep(min(wait, 60))
    lf = lf_window(t_start, t_end, env) if t_start else None
    peaks = prom_peaks(t_start, t_end) if t_start else {}

    # ---- v3.6：环境信息卡（报告 JSON 无 env_info 键则整块跳过） ----
    env_info = rep.get("env_info") or {}
    env_html = ""
    if env_info:
        topo = env_info.get("topology") or {}
        nrow = "；".join("%s（%s）" % (n.get("name"), n.get("role") or n.get("ip"))
                         for n in (topo.get("nodes") or [])[:10]) or "—"
        hw = env_info.get("hardware") or {}
        rt = env_info.get("runtime") or {}
        dg = hw.get("disk_root_gb") or {}
        gpu_txt = "；".join("%s（%s）" % (g.get("name"), g.get("vram"))
                            for g in (hw.get("gpu") or [])) or "本机无 GPU（推理在外部端点）"
        env_html = (
            '<h3>01. 测试环境（v3.6 新增）</h3>'
            '<div class="table-wrap"><table><thead><tr><th style="width:180px">维度</th>'
            '<th>内容</th></tr></thead><tbody>'
            '<tr><td>集群拓扑</td><td>%s<span style="color:#6b7280">（来源 %s）</span></td></tr>'
            '<tr><td>发起节点硬件</td><td>%s · %s 核 · 内存 %s GB · 根盘可用 %s / 共 %s GB</td></tr>'
            '<tr><td>GPU（发起节点）</td><td>%s</td></tr>'
            '<tr><td>运行时口径</td><td>Python %s · 系统版本 %s · 推理模式 <strong>%s</strong></td></tr>'
            '</tbody></table></div>'
            % (esc(nrow), esc(topo.get("source") or "—"),
               esc(hw.get("cpu_model") or "—"), esc(hw.get("cpu_cores") or "—"),
               esc(hw.get("mem_total_gb") or "—"),
               esc(dg.get("free") if dg else "—"), esc(dg.get("total") if dg else "—"),
               gpu_txt,
               esc(rt.get("python") or "—"), esc(rt.get("release") or "—"),
               esc(rt.get("inference_mode") or rep.get("inference_mode") or "—")))

    # ---- v3.6：性能过程曲线（套件级全窗 + 串行模式逐任务切片） ----
    perf = rep.get("perf_series") or {}
    curve_html = ""
    if perf.get("points"):
        curve_html = ('<h3>01. 套件级性能过程曲线（v3.6 新增）</h3>' + _svg_curve(perf))
    pt_curves = [(r.get("id"), r.get("perf_series"), r.get("wall"))
                 for r in results if r.get("perf_series")]
    ptc_html = ""
    if pt_curves:
        blocks = "".join(
            '<div style="margin:12px 0"><div style="font-size:13px;font-weight:700;'
            'color:#16427d;margin-bottom:4px">%s<span style="color:#6b7280;font-weight:400">'
            '（%ss）</span></div>%s</div>' % (esc(rid), esc(w or "-"), _svg_curve(ps))
            for rid, ps, w in pt_curves)
        ptc_html = ('<h3>02. 任务级性能曲线（串行模式，按任务起止窗口切片）</h3>' + blocks)

    # 逐任务 tokens：仅串行（conc==1）时按窗口归属
    per_task_lf = {}
    if conc == 1 and t_start and env.get("LANGFUSE_PUBLIC_KEY"):
        for r in results:
            ts0, w = r.get("t_start"), r.get("wall", 0)
            if ts0:
                per_task_lf[r["id"]] = lf_window(ts0, ts0 + w + 2, env)

    # ---- KPI 卡 ----
    rate = ("%.0f%%" % (100.0 * npass / total)) if total else "-"
    thr = ("%.2f task/s" % (total / wall)) if wall else "-"
    kpis = [("通过率", rate), ("任务数", "%d（并发 %s）" % (total, conc)),
            ("总墙钟", "%ss" % wall), ("吞吐", thr)]
    if lf:
        kpis += [("tokens 总量", "{:,}".format(lf["total_tokens"])),
                 ("GENERATION 次数", str(lf["gen_count"])),
                 ("trace 数", str(lf["traces"])),
                 ("平均链路延迟", ("%ss" % lf["latency_avg"]) if lf["latency_avg"] else "-")]
    # v3.8：KPI 改表格指标带（PAGE_SHELL 无 .kpi 系 CSS，原 div 渲染为裸文本；
    # 与全报告同款 .table-wrap 表格：每行 4 项，表头=指标名，加粗深蓝数值）
    def _kpi_table(pairs):
        if not pairs:
            return ""
        return ('<div class="table-wrap"><table>'
                '<thead><tr>%s</tr></thead><tbody><tr>%s</tr></tbody></table></div>'
                % ("".join("<th>%s</th>" % esc(k) for k, _ in pairs),
                   "".join('<td style="font-size:16px;font-weight:700;'
                           'color:#16427d;white-space:nowrap">%s</td>' % esc(v)
                           for _, v in pairs)))
    kpi_html = "".join(_kpi_table(kpis[i:i + 4]) for i in range(0, len(kpis), 4))

    # ---- 逐任务明细表 ----
    rows = []
    for r in results:
        ok = r.get("passed")
        badge = '<span class="tag green">通过</span>' if ok else '<span class="tag red">失败</span>'
        fails = []
        for j in r.get("judges", []):
            if not j.get("pass"):
                mark = "⚠" if j.get("soft") else "✗"
                fails.append("%s %s：%s" % (mark, j["kind"], esc(j["detail"])[:80]))
        pf = "<br>".join(fails) if fails else '<span style="color:#0f6e56">—</span>'
        pt = per_task_lf.get(r["id"])
        tok = "{:,}".format(pt["total_tokens"]) if pt else "—"
        rows.append(
            "<tr><td><code>%s</code></td><td>%s</td><td>%s</td><td>%s</td>"
            "<td>%s</td><td>%ss</td><td>%ss</td><td>%ss</td><td>%s</td><td>%s</td><td>%s</td></tr>"
            % (esc(r["id"]), esc(r["name"]), esc(r.get("level")), esc(r.get("type")),
               badge, r.get("wall", "-"), r.get("llm_sec", "—"), r.get("tool_sec", "—"),
               r.get("turns", "—"), tok, pf))
    task_table = (
        '<div class="table-wrap"><table><thead><tr><th>ID</th><th>任务</th><th>级别</th>'
        "<th>类型</th><th>结果</th><th>耗时</th><th>LLM(s)</th><th>工具(s)</th>"
        "<th>轮数</th><th>tokens</th><th>未过判据</th></tr></thead><tbody>%s</tbody></table></div>"
        % "".join(rows))

    # v3.8：多用户执行视图（results 带 vuser 时输出分配矩阵）
    vus = {}
    for _r in results:
        _v = _r.get("vuser") or ""
        if _v:
            e = vus.setdefault(_v, {"n": 0, "p": 0, "w": 0.0})
            e["n"] += 1
            e["p"] += 1 if _r.get("passed") else 0
            e["w"] += _r.get("wall", 0) or 0
    if vus:
        _vrows = "".join(
            "<tr><td><code>%s</code></td><td>%d</td><td>%d</td><td>%.0f%%</td><td>%.1fs</td></tr>"
            % (v, e["n"], e["p"], e["p"] * 100.0 / max(e["n"], 1), e["w"] / max(e["n"], 1))
            for v, e in sorted(vus.items()))
        vuser_table = (
            '<h3 style="margin-top:18px">多用户执行视图</h3>'
            '<p style="color:#5a6b85;font-size:13px">每用户一个专属沙箱容器（sandbox-u&lt;账号&gt;），'
            '工作区隔离在 u_&lt;账号&gt; 子树。</p>'
            '<div class="table-wrap"><table><thead><tr><th>用户（loadtest 账号）</th><th>任务数</th>'
            '<th>通过</th><th>通过率</th><th>平均耗时</th></tr></thead><tbody>'
            + _vrows + "</tbody></table></div>")
    else:
        vuser_table = ""

    # ---- 耗时分布条形 + LLM/工具占比 ----
    mx = max([r.get("wall", 0) or 0 for r in results] + [1])
    bars = []
    for r in results:
        w = r.get("wall", 0) or 0
        llm = r.get("llm_sec", 0) or 0
        tool = r.get("tool_sec", 0) or 0
        bw = int(420 * w / mx)
        lb = int(bw * llm / w) if w else 0
        tb = max(int(bw * tool / w) if w else 0, 0)
        color = "#1e5aa8" if r.get("passed") else "#c0392b"
        bars.append(
            '<div class="brow"><span class="bid">%s</span>'
            '<span class="bbar"><span style="display:inline-block;height:14px;width:%dpx;background:%s;border-radius:3px"></span>'
            '<span style="display:inline-block;height:14px;width:%dpx;background:#7da7d9;border-radius:0 3px 3px 0" title="LLM %ss"></span>'
            '<span style="display:inline-block;height:14px;width:%dpx;background:#0f6e56;border-radius:3px" title="工具 %ss"></span>'
            "</span><span class=\"bval\">%ss（LLM %s / 工具 %s）</span></div>"
            % (esc(r["id"]), max(bw - lb - tb, 2), color, lb,
               esc(r.get("llm_sec", 0)), tb, esc(r.get("tool_sec", 0)),
               esc(r["wall"]), esc(r.get("llm_sec", 0)), esc(r.get("tool_sec", 0))))
    bars_html = ('<div class="bars">%s<div class="blegend">图例：<span style="color:#1e5aa8">■</span> 编排/其他 '
                 '<span style="color:#7da7d9">■</span> LLM 时间 <span style="color:#0f6e56">■</span> 工具执行时间</div></div>'
                 % "".join(bars))

    # ---- 节点资源峰值 ----
    prows = []
    for name, _ in NODES:
        p = peaks.get(name, {})
        prows.append("<tr><td>%s</td><td>%s</td><td>%s</td></tr>"
                     % (name, ("%s%%" % p["cpu"]) if "cpu" in p else "—",
                        ("%s%%" % p["mem"]) if "mem" in p else "—"))
    peak_table = ('<div class="table-wrap"><table><thead><tr><th>节点</th>'
                  "<th>CPU 峰值</th><th>内存峰值</th></tr></thead><tbody>%s</tbody></table></div>"
                  % "".join(prows))

    # ---- tokens 段 ----
    if lf:
        lf_rows = ('<div class="table-wrap"><table><thead><tr><th>指标</th><th>值</th></tr></thead><tbody>'
                   "<tr><td>套件窗口 tokens 总量</td><td><strong>{:,}</strong></td></tr>"
                   "<tr><td>输入 / 输出</td><td>{:,} / {:,}</td></tr>"
                   "<tr><td>GENERATION 次数</td><td>{}</td></tr>"
                   "<tr><td>trace 数 / 平均链路延迟</td><td>{} / {}</td></tr>"
                   "</tbody></table></div>").format(
            lf["total_tokens"], lf["prompt_tokens"], lf["completion_tokens"],
            lf["gen_count"], lf["traces"],
            ("%ss" % lf["latency_avg"]) if lf["latency_avg"] else "—")
    else:
        lf_rows = '<div class="callout warn"><span class="ico">!</span><p>Langfuse 聚合不可用（凭据或网络）。</p></div>'
    if per_task_lf:
        pt_rows = "".join(
            "<tr><td>%s</td><td>%s</td><td>%s / %s</td></tr>" % (
                esc(rid), "{:,}".format(a["total_tokens"]) if a else "—",
                "{:,}".format(a["prompt_tokens"]) if a else "—",
                "{:,}".format(a["completion_tokens"]) if a else "—")
            for rid, a in sorted(per_task_lf.items()))
        pt_html = ('<div class="table-wrap"><table><thead><tr><th>任务</th><th>tokens</th>'
                   "<th>输入 / 输出</th></tr></thead><tbody>%s</tbody></table></div>" % pt_rows)
    else:
        pt_html = ('<p>并发 &gt; 1 时任务窗口互相重叠，tokens 不做逐任务归属，仅套件级汇总。</p>')

    # ---- v3.6：资源效率指标块（旧报告无此键则整段跳过，旧内容零改动） ----
    v36 = rep.get("v36_metrics") or {}
    v36_html = ""
    if v36:
        cpu = v36.get("cpu") or {}
        crows = []
        for svc, label in (("orchestrator", "编排器"), ("litellm", "网关 litellm")):
            c = cpu.get(svc) or {}
            if c:
                crows.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                    label,
                    "{:,}".format(int(c.get("cpu_ms_total") or 0)),
                    c.get("avg_cores") if c.get("avg_cores") is not None else "—",
                    c.get("peak_cores") if c.get("peak_cores") is not None else "—"))
        rp = v36.get("replay")
        replay_txt = "—"
        if rp:
            replay_txt = "精确 %s + 轨迹 %s = %s，miss %s" % (
                rp.get("hits_exact", "—"), rp.get("hits_fuzzy", "—"),
                (rp.get("hits_exact") or 0) + (rp.get("hits_fuzzy") or 0),
                rp.get("miss", "—"))
        slow = v36.get("slowest") or []
        slow_txt = "、".join("%s（%ss）" % (s.get("id"), s.get("wall")) for s in slow) or "—"
        v36_html = (
            '<h3>01. 进程级 CPU 与回放统计（v3.6 新增，旧指标完整保留）</h3>'
            '<div class="table-wrap"><table><thead><tr><th>进程</th><th>CPU 累计(ms)</th>'
            '<th>平均核</th><th>峰值核</th></tr></thead><tbody>%s</tbody></table></div>'
            '<div class="table-wrap"><table><thead><tr><th>指标</th><th>值</th></tr></thead><tbody>'
            '<tr><td>CPU ms/任务（编排器）</td><td><strong>%s</strong></td></tr>'
            '<tr><td>CPU ms/request（编排器主指标，定版口径）</td><td><strong>%s</strong></td></tr>'
            '<tr><td>LLM 请求数（mock 回放口径）</td><td>%s</td></tr>'
            '<tr><td>回放命中构成</td><td>%s</td></tr>'
            '<tr><td>长尾任务 Top3（makespan 来源）</td><td>%s</td></tr>'
            '</tbody></table></div>'
            '<div class="callout note"><span class="ico">i</span><p>'
            '容量外推参考 v3.6 结论：编排器核数需求 ≈ 吞吐(task/s) × (0.20~0.31)；'
            '峰值核为 burst 模型（均值与峰值差可达 8~15 倍，均值不可单独用于容量规划）。'
            '真实推理模式下 LLM 请求数由 tokens 段的 GENERATION 计数承担，ms/request 据此换算。</p></div>'
            % (''.join(crows),
               ("{:,}".format(int(v36["cpu_ms_per_task"]))
                if v36.get("cpu_ms_per_task") is not None else "—"),
               ("{:,}".format(int(v36["cpu_ms_per_request"]))
                if v36.get("cpu_ms_per_request") is not None else "—"),
               v36.get("llm_calls") if v36.get("llm_calls") is not None else "—",
               replay_txt, slow_txt))

    content = """
<div class="hero">
  <span class="hero-badge">AgentStack 测试报告 · 套件 {suite} · {started}</span>
  <h1>测试任务集报告：{suite}</h1>
  <p>{npass}/{total} 通过 · 总墙钟 {wall}s · 并发 {conc} · 由 {ver} 自动生成（数据源：报告 JSON + Langfuse + Prometheus）</p>
</div>

<h2>一、结果总览</h2>
{kpi}
{env_html}

<h2>二、逐任务明细</h2>
{task_table}
{vuser_table}

<h2>三、耗时分布与 LLM/工具时间占比</h2>
{bars}

<h2>四、性能过程曲线与节点资源峰值（跑测窗口）</h2>
{curve_html}
{ptc_html}
<h3>03. 节点资源峰值</h3>
{peak_table}
{v36_html}

<h2>五、tokens 用量</h2>
{lf_rows}
<h3>01. 逐任务归属</h3>
{pt_html}

<h2>六、回放与数据源</h2>
<ul>
  <li>Langfuse trace 回放：<a href="{lf_url}">{lf_url}</a>（免登录入口；跑测窗口见上方时间戳）</li>
  <li>Grafana 资源看板：<a href="{gf_url}">{gf_url}</a>（免登录，回看跑测窗口曲线）</li>
  <li>数据 JSON：<code>reports/{json_name}</code>（判分与逐任务字段以此为准）</li>
</ul>

<h2>七、口径说明</h2>
<div class="callout note"><p>① tokens 按时间窗归属：串行（并发 1）附加逐任务明细，并发运行仅套件级汇总；
② Langfuse 批量入库延迟 10~25s，生成前已等待 {wait:.0f}s 追平；
③ 节点峰值为 Prometheus query_range（步长 5s）在跑测窗口内的最大值；
④ 本报告由 {ver} 于 {gen_at} 自动生成。</p></div>
""".format(suite=suite, started=started, npass=npass, total=total, wall=wall,
           conc=conc, ver=SELF_VER, kpi=kpi_html, task_table=task_table, vuser_table=vuser_table,
           bars=bars_html, peak_table=peak_table, v36_html=v36_html, lf_rows=lf_rows,
           pt_html=pt_html, lf_url=LF_PUBLIC, gf_url=GF_PUBLIC,
           json_name=os.path.basename(rep.get("_src", "")), wait=LF_WAIT,
           env_html=env_html, curve_html=curve_html, ptc_html=ptc_html,
           gen_at=time.strftime("%Y-%m-%d %H:%M"))
    return content


def main():
    if len(sys.argv) < 2:
        sys.exit("用法: reportgen.py <report.json> [html输出目录]")
    src = sys.argv[1]
    outdir = sys.argv[2] if len(sys.argv) > 2 else os.path.join(REPORTS_DIR, "html")
    rep = json.load(open(src, encoding="utf-8"))
    rep["_src"] = src
    env = _lf_env()
    content = build_content(rep, env)
    html = PAGE_SHELL.replace("%%CONTENT%%", content)
    # 标题替换（模板 <title> 为占位符）
    html = html.replace(
        "<title>{{TITLE}}</title>",
        "<title>AgentStack 测试报告 · %s · %s</title>"
        % (esc(rep.get("suite", "-")), esc(rep.get("started", ""))))
    # 标题与样式微调（报告页无目录加宽场景）
    os.makedirs(outdir, exist_ok=True)
    out = os.path.join(outdir, os.path.basename(src).replace(".json", ".html"))
    with open(out, "w", encoding="utf-8") as f:
        f.write(html)
    print("HTML 报告: %s" % out)


if __name__ == "__main__":
    main()

