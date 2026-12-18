"""组件实现注册表：name -> 模块。未注册组件 = 占位（plan 展示、install 跳过）"""
import importlib

REGISTRY = {
    "registry": "engine.components.registry",
    "sharedstore": "engine.components.sharedstore",
    "datastore": "engine.components.datastore",
    "gateway": "engine.components.gateway",
    "orchestrator": "engine.components.orchestrator",
    "portal": "engine.components.portal",
    "sandbox": "engine.components.sandbox",
    "mcp-fs": "engine.components.mcpfs",
    "evalscope": "engine.components.evalscope",
    "knowledge": "engine.components.knowledge",
    "tracing": "engine.components.tracing",
    "observability": "engine.components.observability",
    "cli": "engine.components.cli",
    "mock": "engine.components.mock",
    # v4.2：TB2 评测通道组件化
    "tb2": "engine.components.tb2",
}


def get_impl(name):
    mod_path = REGISTRY.get(name)
    if not mod_path:
        return None
    return importlib.import_module(mod_path)


def healthcheck(name, ctx):
    impl = get_impl(name)
    if impl is None:
        return True, "(占位)"
    return impl.healthcheck(ctx)


def post_destroy(name, ctx):
    impl = get_impl(name)
    if impl is not None and hasattr(impl, "post_destroy"):
        impl.post_destroy(ctx)
