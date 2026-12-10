"""HTTP 契约快照(golden test)— 把"契约只增不改"从人肉约定变成 CI 强制

/api/RH_ComfyUI/models 系列接口的既有字段是对外契约:字段只能新增,不能改名、
删除或变类型。本文件冻结 ModelEntry 与目录顶层结构的字段快照;若某次改动
让这里失败,说明它破坏了下游(HTTP 调用方 / Agent)的兼容性 —— 正确做法是
新增字段,而不是修改本快照迁就实现。
"""

from RH_ComfyUI.rh_models.api import ModelEntry

# ModelEntry.to_dict() 的冻结快照:字段名 → 类型。只增不改。
_MODEL_ENTRY_GOLDEN: dict[str, type] = {
    "name": str,
    "display_name": str,
    "task_type": str,
    "backend": str,
    "backend_model": type(None),  # Optional[str], 默认 None
    "description": str,
    "point_cost": int,
    "priority": int,
    "available": bool,
    "unavailable_reason": type(None),  # Optional[str], 默认 None
    "supported_tasks": list,
    "input_schema": dict,
    "output_schema": dict,
    "requirements": list,
    "card": dict,
    "channels": list,
    "execution_mode": str,
    "accepts_images": bool,
    "max_input_images": int,
    "point_range": dict,
    "catalog_group": str,
    "supports_cancel": bool,
    "supports_remote_cancel": bool,
    "avg_elapsed_ms": type(None),  # Optional[int], 默认 None
    "latency_sample_count": int,
    "avg_point_cost": type(None),  # Optional[int], 默认 None
    "median_point_cost": type(None),  # Optional[int], 默认 None
    "point_cost_sample_count": int,
    "avg_unit_point_cost": type(None),  # Optional[float], 默认 None
    "median_unit_point_cost": type(None),  # Optional[float], 默认 None
    "point_cost_unit": type(None),  # Optional[str], 默认 None
    "unit_cost_sample_count": int,
    "today_users": int,
    "today_calls": int,
    "recent_3d_users": int,
    "recent_3d_calls": int,
    "recent_failure_rate": float,
    "recent_terminal_count": int,
    "active_tasks": int,
    "congestion_level": str,
}


def test_model_entry_contract_fields_frozen():
    entry = ModelEntry(name="m", display_name="M", task_type="image", backend="b").to_dict()
    for field_name, expected_type in _MODEL_ENTRY_GOLDEN.items():
        assert field_name in entry, f"契约字段被删除/改名: {field_name}"
        assert isinstance(entry[field_name], expected_type), (
            f"契约字段类型改变: {field_name} 期望 {expected_type.__name__}, 实际 {type(entry[field_name]).__name__}"
        )
    # 新增字段合法,但必须有意识地补进快照(保证本测试持续覆盖全量契约)
    extra = set(entry) - set(_MODEL_ENTRY_GOLDEN)
    assert not extra, f"ModelEntry 新增了未冻结进契约快照的字段: {sorted(extra)}"


def test_model_entry_optional_fields_accept_str():
    # backend_model / unavailable_reason 是 Optional[str]:赋值后必须序列化为 str
    entry = ModelEntry(
        name="m",
        display_name="M",
        task_type="image",
        backend="b",
        backend_model="vendor-x",
        unavailable_reason="缺配置",
    ).to_dict()
    assert isinstance(entry["backend_model"], str)
    assert isinstance(entry["unavailable_reason"], str)


def test_model_entry_latency_fields_accept_int():
    entry = ModelEntry(
        name="m",
        display_name="M",
        task_type="image",
        backend="b",
        avg_elapsed_ms=14200,
        latency_sample_count=12,
        avg_point_cost=104,
        median_point_cost=102,
        point_cost_sample_count=12,
        avg_unit_point_cost=104.5,
        median_unit_point_cost=102.0,
        point_cost_unit="per_image",
        unit_cost_sample_count=12,
        today_users=25,
        today_calls=88,
        recent_3d_users=64,
        recent_3d_calls=240,
        recent_failure_rate=0.05,
        recent_terminal_count=20,
        active_tasks=3,
        congestion_level="busy",
    ).to_dict()
    assert entry["avg_elapsed_ms"] == 14200
    assert entry["latency_sample_count"] == 12
    assert entry["avg_point_cost"] == 104
    assert entry["median_point_cost"] == 102
    assert entry["point_cost_sample_count"] == 12
    assert entry["avg_unit_point_cost"] == 104.5
    assert entry["median_unit_point_cost"] == 102.0
    assert entry["point_cost_unit"] == "per_image"
    assert entry["unit_cost_sample_count"] == 12
    assert entry["today_users"] == 25
    assert entry["today_calls"] == 88
    assert entry["recent_3d_users"] == 64
    assert entry["recent_3d_calls"] == 240
    assert entry["recent_failure_rate"] == 0.05
    assert entry["recent_terminal_count"] == 20
    assert entry["active_tasks"] == 3
    assert entry["congestion_level"] == "busy"


def test_channels_item_contract():
    # channels 列表项: name/vendor_model/available + cancel 能力字段
    entry = ModelEntry(
        name="m",
        display_name="M",
        task_type="image",
        backend="b",
        channels=[
            {
                "name": "ark",
                "vendor_model": "seedance-2",
                "available": True,
                "supports_cancel": True,
                "supports_remote_cancel": True,
            }
        ],
    ).to_dict()
    item = entry["channels"][0]
    assert set(item) >= {
        "name",
        "vendor_model",
        "available",
        "supports_cancel",
        "supports_remote_cancel",
    }
    assert isinstance(item["name"], str) and isinstance(item["available"], bool)
    assert isinstance(item["supports_cancel"], bool)
    assert isinstance(item["supports_remote_cancel"], bool)


def test_catalog_top_level_contract():
    # build_model_catalog 顶层结构快照(webapi 的 ModelCatalog 响应模型同源)
    import asyncio

    from RH_ComfyUI.rh_models.api import build_model_catalog

    catalog = asyncio.run(build_model_catalog(include_unavailable=True))
    for key, expected_type in {
        "task_types": list,
        "task_display": dict,
        "total": int,
        "available_count": int,
        "models": list,
    }.items():
        assert key in catalog, f"目录契约字段缺失: {key}"
        assert isinstance(catalog[key], expected_type)
    # 目录内每个模型条目也必须满足 ModelEntry 冻结快照的字段集
    for m in catalog["models"]:
        missing = set(_MODEL_ENTRY_GOLDEN) - set(m)
        assert not missing, f"目录条目缺契约字段: {sorted(missing)}"
