"""RH_ComfyUI — AIGC 统一生成插件"""

from gsuid_core.sv import Plugins
from gsuid_core.server import on_core_start, on_core_shutdown

Plugins(
    name="RH_ComfyUI",
    force_prefix=["rh", "cf", "RH"],
    allow_empty_prefix=False,
)

# 触发 rh_models 的 setup():挂载 /api/RH_ComfyUI/models 系列 FastAPI 路由 + 注册命令
# 其余业务子包在此显式装载(顺序确定),配合下方模块身份统一,
# 无论本树经哪条路径先被 import(嵌套加载器 / 跨插件 re-export / 测试),
# 加载器后续的 cached_import 都会直接复用,不再 exec 出第二棵模块树。
# rh_webconsole 在 import 时登记 Web 页面(Hub 插件配置界面的「模型与供应商看板」按钮)
# 并挂 /api/RH_ComfyUI/dashboard/overview。
from . import (  # noqa: F401, E402
    core,
    utils,
    models,
    rh_help,
    rh_admin,
    rh_agent,
    rh_models,  # noqa: F401, E402
    rh_generate,
    rh_webconsole,  # noqa: F401, E402
)

# ── 模块身份统一:三种 import 前缀共享同一棵模块树 ──
# (防止注册表 / 负载均衡熔断状态分裂、@on_core_start 钩子重复执行)
from .utils.module_identity import unify_module_identity  # noqa: E402

# 确保配置在初始化时被注册到 gsuid_core 网页控制台
from .rh_config.comfyui_config import PLUGIN_CONFIG, SERVICE_CONFIG  # noqa: F401, E402

unify_module_identity(__name__)


@on_core_start
async def init_pipeline_system() -> None:
    """启动时初始化 Pipeline 注册表和 Backend 注册表"""
    from .utils.backends import init_backends
    from .utils.core.pipeline import pipeline_registry
    from .rh_config.fish_models import migrate_stored_fish_enabled

    migrate_stored_fish_enabled()

    # 1. 注册后端（返回 AdapterRegistry 实例）
    registry = init_backends()

    # 2. 装载模型注册表(全编程式:models/*/defs.py 的模型类 + entry points 外部模型)
    #    NodeDef 由各模型类的 node_def() 用代码构建,不再从 YAML 加载
    from .models import discover_builtin_models

    model_count = discover_builtin_models()

    # 2.5 同步 OpenAI 兼容供应商池: 按配置把各家供应商挂到现有模型(需在模型注册后)
    from .core import bind_config_resync, register_resync_hook
    from .utils.backends.openai_image import sync_openai_image_providers

    sync_openai_image_providers()
    register_resync_hook("openai_image", sync_openai_image_providers)
    bind_config_resync(SERVICE_CONFIG, frozenset({"OpenAI_Image_Providers"}))

    from .utils.backends.azure_image.setup import register_azure_image

    register_azure_image()
    register_resync_hook("azure_image", register_azure_image)
    bind_config_resync(SERVICE_CONFIG, frozenset({"Azure_Image_Enable", "Azure_Image_Deployment"}))

    # 3. 注册 AI 知识库
    from .rh_generate._knowledge import register_pipeline_knowledge

    register_pipeline_knowledge()

    # 4. 刷新 AIGC 创作代理节点（装配最新就绪的模型列表与调用指引）
    from .rh_agent import register_rh_aigc_agent

    register_rh_aigc_agent()
    register_resync_hook("rh_aigc_agent", register_rh_aigc_agent)

    from .rh_models.api import invalidate_catalog_http_cache

    register_resync_hook("model_catalog_cache", invalidate_catalog_http_cache)

    from gsuid_core.logger import logger

    from .core.routing.registry import model_registry
    from .utils.database.models import RHComfyuiTaskRecord
    from .core.telemetry.latency import model_latency_tracker

    # 5. 触发统计模块加载(语法/import 错误在启动期立即暴露,优于运行时爆炸)
    from .utils.database.statistics import record_task

    _ = (record_task, RHComfyuiTaskRecord)

    def _active_model_names() -> frozenset[str]:
        return frozenset(m.name for m in model_registry.all_models())

    model_latency_tracker.set_active_models_provider(_active_model_names)
    await model_latency_tracker.initialize_on_start(active_models=_active_model_names())

    from .utils.database.key_prefix_backfill import schedule_key_prefix_backfill

    schedule_key_prefix_backfill()

    logger.info(
        f"[RHComfyUI] 初始化完成: {len(pipeline_registry.all_pipelines())} 个 Pipeline, "
        f"{len(registry.all())} 个 Backend, {model_count} 个模型, 统计模块已就绪"
    )


@on_core_shutdown
async def shutdown_pipeline_system() -> None:
    """优雅关机:把内存中尚未落盘的模型耗时窗口原子写盘。"""
    from .core.telemetry.latency import model_latency_tracker

    await model_latency_tracker.shutdown_flush()
