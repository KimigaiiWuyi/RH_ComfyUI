"""ModelRegistry — 模型注册表(内置/外部统一扩展点)

注册途径(按加载顺序):
1. 开源内置:models/__init__.py 的 discover_builtin_models() 在 on_core_start
   时装载(YAML 桥接模型 + 编程式模型类),import/调用即注册。
2. Python entry points:pip 包在 pyproject.toml 声明
   [project.entry-points."rh_comfyui.models"],启动时自动加载(可选途径)。
3. 外部插件直接调用:外部插件在自己的 @on_core_start 里 import 本模块并调
   register_model()。注册表接受任意时点注册。

去重规则:同 name 后注册者覆盖先注册者并打 warning(允许外部插件覆盖内置
同名模型,例如把内置 seedance2 换成走自定义通道的版本)。
"""

from __future__ import annotations

import threading
from typing import TypeVar, Callable, Optional, Sequence

from gsuid_core.logger import logger

from ..schema.request import TaskType
from ..base.generation import AIGCGenerationBase

T = TypeVar("T", bound=AIGCGenerationBase)
_N = TypeVar("_N")


def clean_key(s: str) -> str:
    """归一化比较键:忽略大小写与 -/_/./空格 分隔符(h3image ≡ h3-image ≡ h3_image)。"""
    return s.lower().replace("-", "").replace("_", "").replace(" ", "").replace(".", "")


def match_partial_name(candidates: Sequence[_N], partial: str, name_of: Callable[[_N], str]) -> Optional[_N]:
    """精确 → 前缀 → 包含 → 归一化(去分隔符) 多级模糊匹配(ModelRegistry / PipelineRegistry 共用)

    比较一律忽略大小写:命令入口会把首词 lower(),模型名如 IndexTTS2.5 才能命中。
    归一化比较允许输入 h3image 或 h3-image 匹配到 minimax_h3_image。
    """
    key = (partial or "").lower()
    if not key:
        return None
    for c in candidates:
        if key == name_of(c).lower():
            return c
    for c in candidates:
        if name_of(c).lower().startswith(key):
            return c
    for c in candidates:
        if key in name_of(c).lower():
            return c
    clean_k = clean_key(key)
    if clean_k:
        for c in candidates:
            if clean_k == clean_key(name_of(c)):
                return c
        for c in candidates:
            if clean_key(name_of(c)).startswith(clean_k):
                return c
        for c in candidates:
            if clean_k in clean_key(name_of(c)):
                return c
    return None


class ModelRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._models: dict[str, AIGCGenerationBase] = {}
        self._version: int = 0

    @property
    def version(self) -> int:
        return self._version

    def register(self, model: AIGCGenerationBase) -> bool:
        """注册或覆盖同名模型。返回是否为新 name。

        同 name 且同实现(模块+类名)再挂一次:静默覆盖实例,不打 warning。
        同 name 换了实现:warning 后覆盖。新 name:打一条注册 info。
        """
        new_key = f"{type(model).__module__}.{type(model).__qualname__}"
        with self._lock:
            existing = self._models.get(model.name)
            self._models[model.name] = model
            self._version += 1
        if existing is None:
            logger.info(f"[ModelRegistry] 注册模型: {model.name} ({model.display_name})")
            return True
        old_key = f"{type(existing).__module__}.{type(existing).__qualname__}"
        if old_key != new_key:
            logger.warning(f"[ModelRegistry] 模型 {model.name} 被重复注册,新实现 {new_key} 覆盖旧实现")
        return False

    def unregister(self, name: str) -> None:
        with self._lock:
            if name in self._models:
                self._models.pop(name, None)
                self._version += 1

    def clear(self) -> None:
        """测试用:清空注册表"""
        with self._lock:
            if self._models:
                self._models.clear()
                self._version += 1

    def get(self, name: str) -> Optional[AIGCGenerationBase]:
        return self._models.get(name)

    def by_modality(self, modality: TaskType) -> list[AIGCGenerationBase]:
        return [m for m in self._models.values() if m.modality == modality]

    def all_models(self) -> list[AIGCGenerationBase]:
        return list(self._models.values())

    def find_by_partial_name(self, partial: str, modality: TaskType) -> Optional[AIGCGenerationBase]:
        """精确 → 前缀 → 包含 → 归一化 多级模糊匹配"""
        return match_partial_name(self.by_modality(modality), partial, lambda m: m.name)


model_registry = ModelRegistry()


def register_model(cls: type[T]) -> type[T]:
    """类装饰器:实例化并注册(模型类必须可无参构造)"""
    model_registry.register(cls())
    return cls


def load_entry_point_models() -> int:
    """加载 pip 包通过 entry points 提供的模型(外部插件接入途径之一)"""
    from importlib.metadata import entry_points

    count = 0
    for ep in entry_points(group="rh_comfyui.models"):
        try:
            obj = ep.load()  # 模块(import 即注册)或可调用(返回模型类列表)
        except Exception as e:  # noqa: BLE001 — 单个外部包损坏不拖垮启动
            logger.warning(f"[ModelRegistry] entry point {ep.name} 加载失败: {e}")
            continue
        if callable(obj) and not isinstance(obj, type):
            produced = obj()  # 工厂:应返回模型类列表
            if not isinstance(produced, list):
                logger.warning(f"[ModelRegistry] entry point {ep.name} 工厂未返回列表,跳过")
                continue
            for model_cls in produced:
                if isinstance(model_cls, type) and issubclass(model_cls, AIGCGenerationBase):
                    model_registry.register(model_cls())
                    count += 1
        else:
            count += 1
    return count


__all__ = [
    "ModelRegistry",
    "model_registry",
    "register_model",
    "load_entry_point_models",
    "match_partial_name",
    "clean_key",
]
