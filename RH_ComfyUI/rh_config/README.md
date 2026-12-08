# rh_config — 配置管理模块

`rh_config` 定义 RH_ComfyUI 的可配置项，并创建两个持久化配置实例。
配置分为上游服务凭证与插件运行行为两组，均通过 Web 控制台热修改；业务代码每次使用时重新读取，禁止缓存到模块级。

## 文件结构

```
rh_config/
├── comfyui_config.py   # SERVICE_CONFIG / PLUGIN_CONFIG 单例
├── plugin_config.py    # 插件行为配置（并发、超时、积分、负载均衡）
├── service_config.py   # 上游服务配置（API Key、Base URL、启用模型）
└── fish_models.py      # Fish Audio 模型目录辅助
```

## 配置实例

`comfyui_config.py` 导出：

```python
SERVICE_CONFIG = StringConfig("RHComfyUI-Service", SERVICE_CONFIG_PATH, SERVICE_CONFIG_DEFAULT)
PLUGIN_CONFIG = StringConfig("RHComfyUI-Plugin", PLUGIN_CONFIG_PATH, PLUGIN_CONFIG_DEFAULT)
```

读取方式：

```python
from ..rh_config.comfyui_config import PLUGIN_CONFIG

concurrency = PLUGIN_CONFIG.get_config("Channel_Concurrency").data
```

## 插件行为配置（plugin_config.py）

| 配置键 | 默认值 | 说明 |
|--------|--------|------|
| `Channel_Concurrency` | `10` | 非 RunningHub 供应商通道并发上限，也是 `(model, channel)` 闸基线 |
| `RH_Channel_Concurrency` | `1` | `rh_app / runninghub / comfyui` 共享的 RunningHub 账户并发上限 |
| `FG_Reserved_Slots` | `0` | 前台预留并发槽数；`0` 表示自动 `max(1, limit // 3)`，仅 `limit >= 2` 生效 |
| `Dispatch_Timeout` | `3600` | 单任务排队加执行的总超时预算（秒），`0` 表示不限制 |
| `Dry_Run` | `False` | 拦截全部出站生成请求，用于调试 |
| `Load_Balance_Mode` / `Failure_Threshold` | `round_robin` / `3` | 通道负载均衡策略与熔断阈值 |
| `Default_Point` / `*_Point` | 见源码 | 新用户初始积分与各任务兜底价格 |

并发闸由 `core/dispatch/concurrency.py` 实现：`dispatch_priority <= 0` 为交互式前台，`dispatch_priority > 0` 为后台批量任务。配置热更新会在保留在途许可与等待队列的前提下原地调整，不能通过丢弃旧闸突破硬并发上限。

## 上游服务配置（service_config.py）

`service_config.py` 按供应商分组定义 API Key、Base URL、启用模型列表与供应商私有并发上限。完整键名以源码和 Web 控制台为准；新增上游键时同步更新 `.agents/skills/rh-comfyui-development/references/09-backends-and-config.md`。

## 配置影响范围

```
Channel_Concurrency / RH_Channel_Concurrency / FG_Reserved_Slots
    ──→ core/dispatch/concurrency.py（两层两档优先级并发闸）
Dispatch_Timeout ──→ core/dispatch/dispatcher.py（排队 + 执行总预算）
ComfyUI_BaseURL / RH_apikey ──→ utils/backends/comfyui、rh_app
OpenAI_Image_* ──→ utils/backends/openai_image 供应商池
*_Point ──→ 模型 estimate_cost 与兜底计费
```
