"""route() — 模型路由(所有入口共用)

五级策略(平移旧 utils/core/router.py,数据源换成 model_registry):
1. 用户显式 model → 精确匹配;失败则同模态内模糊匹配 + supports() 过滤
2. 输入档案匹配   → by_modality(task_type) 内 supports(request) 过滤
3. 可用性过滤     → 逐个 await model.check_available()(纯配置读取)
4. 优先级 + 随机  → priority 最高组内随机
"""

from __future__ import annotations

import random
from typing import Optional

from gsuid_core.logger import logger

from .registry import ModelRegistry, clean_key, model_registry, match_partial_name
from ..base.errors import ModelUnavailableError
from ..schema.request import GenerationRequest
from ..base.generation import AIGCGenerationBase


async def _collect_unavailable_reasons(candidates: list[AIGCGenerationBase]) -> str:
    reasons: list[str] = []
    for m in candidates:
        reasons.append(f"- {await m.unavailable_reason()}")
    return "\n".join(reasons)


async def route(
    request: GenerationRequest,
    registry: Optional[ModelRegistry] = None,
) -> AIGCGenerationBase:
    """将 GenerationRequest 路由到最合适的模型实例"""
    if registry is None:
        registry = model_registry

    from ...utils.backends.http_retry import is_strict_create_once

    if request.model and is_strict_create_once():
        model = registry.get(request.model) or match_partial_name(
            registry.by_modality(request.task_type), request.model, lambda m: m.name
        )
        if model is None or model.modality != request.task_type or not model.supports(request):
            raise ModelUnavailableError(f"指定模型 {request.model} 不支持当前请求，未切换模型")
        if not await model.check_available():
            raise ModelUnavailableError(f"指定模型 {request.model} 暂不可用，未切换模型")
        return model

    # ── 1. 用户显式指定 model ──
    if request.model:
        model = registry.get(request.model)
        if model is not None and model.modality == request.task_type and model.supports(request):
            if await model.check_available():
                logger.info(f"[Router] 用户指定模型: {model.name}")
                return model
            logger.warning(f"[Router] 用户指定模型 {model.name} 不可用,回退自动选择")
        else:
            # parser 按 match_partial_name 归一化档剥离模型 token(h3image/h3-image),
            # 这里必须用同一归一化键包含比较,否则别名 token 被剥离后静默落到自动选模
            clean = clean_key(request.model)
            matches = [
                m
                for m in registry.by_modality(request.task_type)
                if m.supports(request) and clean and clean in clean_key(m.name)
            ]
            matches.sort(key=lambda m: m.priority, reverse=True)
            for m in matches:
                if await m.check_available():
                    logger.info(f"[Router] 模糊匹配模型: {request.model} → {m.name}")
                    return m
            if matches:
                logger.warning(f"[Router] 模糊匹配到 {request.model},但均不可用,回退自动选择")

    # ── 2. 候选(同模态 + 输入档案兼容) ──
    candidates = [m for m in registry.by_modality(request.task_type) if m.supports(request)]
    if not candidates:
        raise ModelUnavailableError(
            f"任务类型 {request.task_type.value} 没有与当前输入匹配的模型(图片数={len(request.images)})"
        )

    # ── 3. 可用性过滤 ──
    available: list[AIGCGenerationBase] = []
    for m in candidates:
        if await m.check_available():
            available.append(m)

    if not available:
        reasons = await _collect_unavailable_reasons(candidates)
        raise ModelUnavailableError(f"所有 {len(candidates)} 个候选模型均不可用:\n{reasons}")

    # ── 4. 优先级 + 随机 ──
    available.sort(key=lambda m: m.priority, reverse=True)
    top_priority = available[0].priority
    top_group = [m for m in available if m.priority == top_priority]
    selected = random.choice(top_group)
    logger.info(f"[Router] 优先级选择: {selected.name} (priority={top_priority})")
    return selected


__all__ = ["route"]
