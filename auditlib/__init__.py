"""auditlib —— 审计旁路（spool + 汇聚）。

    from auditlib import spool
    spool.emit(action="exec", decision="allow", channel="ssh",
               target="10.0.0.12", payload={"cmd": cmd, "auth_type": "key"})

零第三方依赖：sshmcp 的 venv 里也会有一份（prepare_components.sh 拷进
site-packages），引擎侧则直接从 /opt/agentstack 下导入。两边必须是同一份源码，
否则会出现"审计字段一边有一边没有"。
"""

__all__ = ["spool", "shipper"]
__version__ = "4.1.0"
