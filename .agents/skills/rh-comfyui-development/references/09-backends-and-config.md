# 九、后端(utils/backends)、映射器(utils/mappers)与配置体系

## 9.1 后端 Adapter 层

`utils/backends/` 是所有上游通信细节的家。每个后端是一个 `Adapter` 子类
(`base.py`),注册进 `backend_registry`(`init_backends()` 启动时调用)。

出站 HTTP 的传输层抖动(ReadError 等)统一走 `http_retry.py`:等 5 秒重试,
共 5 次才向上报网络错误。新 backend 的 `AsyncClient` 用 `RetryingAsyncClient`,
aiohttp 路径包 `call_with_network_retry`;不要在 poll 循环再叠一层。详见
[§4.5.1](./04-channels-and-providers.md)。

| 后端名(backend 字段) | 目录 | 上游 | 说明 |
|---|---|---|---|
| `comfyui` | `comfyui/` | 本地/远程 ComfyUI | WebSocket + workflow JSON;可 cancel(local interrupt 或 RH `/task/openapi/cancel`);可 history resume |
| `gpt-image-2` | `gpt_image2/` | OpenAI 兼容协议 | 文生图/图生图/编辑自适应;凭证可指向 OneAPI/NewAPI 等网关(注意名字带**连字符**) |

> **Gemini 不是 Adapter**:`gemini_image/` 提供一个 `GeminiImageChannel`,内部走
> **官方 google-genai SDK 的 `models.generate_content`**(不手拼 REST,也不要走
> `interactions.create`:它会把生图 ID 改写成 `…-agent`,参考图 400)。
> 双模由 `Gemini_Image_Use_Vertex` 决定,不要再用「填了 Project ID 就走 Vertex」。
> 模型 ID 两边相同,开关不改 `generate_content` 的 model。
> banana2(`gemini-3.1-flash-image`)与 banana2.1(`gemini-nano-banana-2.1`)
> 共用这条通道,参数和价格分开,各自在 `channel_bindings()` 里挂上。
| `rh_app` | `rh_app/` | RunningHub **AI 应用** | webapp id=`workflow_file`;与 comfyui **不同 API**;**无** remote cancel;可 query resume |
| `minimax` | `minimax/` | MiniMax | 图片 + 语音(T2A);H3 视频走独立 `minimax-h3` 通道 |
| `mimo` | `mimo/` | MiMo TTS | 语音 |
| `tx_aiart` | `tx_aiart/` | 腾讯云混元 AI 艺术 | ImageOutpainting 扩图;TC3-HMAC,不依赖官方 SDK;凭证 `TX_AIArt_secret_id` / `TX_AIArt_secret_key` |

> **Seedance 不在此表**:它不再是 Adapter。每家供应商(ark/runninghub/网关)
> = 一个 `SeedanceProviderChannel`(`seedance/channel.py`),由通用 `LoadBalancer`
> 统一排序/熔断/故障切换(见下)。

> **openai_image 也不是 Adapter**:`openai_image/` 是"OpenAI 兼容供应商池"——
> 网页控制台 `OpenAI_Image_Providers` 每行一家供应商,`sync_openai_image_providers()`
> 把每家包成 `OpenAIImageChannel` 经 `channel_registry` 挂到现有图片模型上。
> 详见 [13 章](./13-openai-provider-pool.md)。

Adapter 协议(5 成员):`name` / `check_available()` / `get_unavailable_reason()` /
`capabilities()` / `execute(request, node, on_progress) -> NodeOutput`。

**分工边界**:Adapter 管通信与厂商协议;模型类(models/)管参数面与校验;
`AdapterChannel`(models/bridge.py)把 Adapter 适配为 ProviderChannel 供
ABC 执行链使用。新上游 = 新 Adapter(或直接写 ProviderChannel,见 04 章)。

> **`rh_app` ≠ `comfyui`**:即便共用 `RH_apikey`,取消/resume 能力不同。
> 详见 [§二十 §20.2](./20-cancel-resume-and-wire-audit.md)。
> 异步 backend 须:create 后 `bind_vendor_cancel`、POST 前 `set_wire_*`。

### Seedance 的 Provider 子层与多通道(2026-07 起单层负载均衡)

`backends/seedance/` 内部:`provider.py`(SeedanceProvider 细粒度抽象:
render/parse/poll + 形态/分辨率支持声明)保留;`channel.py`
(`SeedanceProviderChannel` 把一个 SeedanceProvider 包装成通用 `ProviderChannel`
+ `builtin_seedance_channels()` 构造内置 ark/runninghub 通道)。

各家供应商 = 一个通道,`models/video/overrides.py` 的 `SeedanceVideoModel`
在 `channel_bindings()` 里组装 ark + runninghub +(外部插件经
`channel_registry` 注入的网关),统一交给通用 `LoadBalancer`(core/routing/balancer.py)
排序/熔断/故障切换 —— **不再有后端内部的第二层负载均衡**(旧
`registry.order_candidates` / `SeedanceAdapter` 已删)。
`backend_models`(ark/runninghub → 各家模型 ID)声明在 defs.py 的 `node_def()`
里,做各通道的 `vendor_model`;节点级 `provider` 字段可固定走某家。

## 9.2 映射器(utils/mappers)

mapper = "GenerationRequest → 厂商 payload / ComfyUI workflow" 的纯函数。
`node_def()` 里 `mode="programmatic"` + `mapper_func=xxx` 直接引用
(defs.py 顶部 `from ...utils.mappers.xxx import yyy`);
`mode="declarative"` + `mappings=[{source, target}]` 用于简单的
ComfyUI 字段注入。

| 文件 | 服务的模型 |
|---|---|
| `gpt_image2.py` | banana2 / banana_pro / gpt-image-2 |
| `gemini_image.py` | banana1 / banana2 / banana2.1 / banana_pro(generate_content;2=`gemini-3.1-flash-image`,2.1=`gemini-nano-banana-2.1`,pro=`gemini-3-pro-image`) |
| `image_edit.py` | qwen_2511(图片编辑) |
| `minimax_text2image.py` | minimax_image01 |
| `video.py` | wan2.2_videogen(含 t2v/i2v 工作流切换) |
| `music.py` | ace_step1.5 |
| `speech.py` | IndexTTS2(含参考音频注入) |
| `mimo_speech.py` / `minimax_speech.py` | mimo_tts / minimax_t2a_speech |
| `minimax_h3_billing.py` | minimax_h3 动态积分 |

改某模型的请求组装 → 改对应 mapper;改参数面(校验/调用方表单)→ 改 defs 的
PortSpec。两者必须同步(mapper 消费的字段要在 inputs 里声明)。
catalog-only 键(`frame_mode` / `image_size` / `task_mode` 等)从
`request.params` 读,见 [§6.6](./06-entry-points.md)。

## 9.3 配置体系(rh_config/)

两个配置实例,都自动注册进 gsuid_core 网页控制台:

**SERVICE_CONFIG(service_config.py)— 上游凭证/地址**

| 键 | 用途 |
|---|---|
| `ComfyUI_Enable` / `ComfyUI_BaseURL` / `RH_BaseURL` / `ComfyUI_Enabled_Workflows` | ComfyUI / RunningHub 总开关(默认开) + ComfyUI 地址 + RunningHub 官方/反代根地址(默认 `https://www.runninghub.cn`,供 RH AI 应用与 ComfyUI 代理模式共用) + **启用工作流列表**(GsListStrConfig,勾选/自填内部模型名或 json,改完即时生效) |
| `RH_apikey` / `RH_App_Enabled_Apps` | RunningHub 通用 Key + **启用的 RH AI 应用**(GsListStrConfig,默认勾满 anima/多角度/抠图/高清/扩图;留空则全关;改完即时生效) |
| `OpenAI_Image_apikey` / `OpenAI_Image_BaseURL` | OpenAI 兼容生图(已并入下方供应商池) |
| `Gemini_Enable` / `Gemini_Image_BaseURL` / `Gemini_Image_apikey` / `Gemini_Image_Use_Vertex` / `Gemini_Image_Project_ID` / `Gemini_Image_Location` / `Gemini_Image_SA_File` / `Gemini_Enabled_Models` | Gemini 生图/视频/语音(总开关置第 1 项;`BaseURL` 置第 2 项,默认官方 `https://generativelanguage.googleapis.com`,留空亦直连官方,可改自定义反代,仅 AI Studio 生效;**显式开关** `Use_Vertex` 决定模式:开=VertexAI+ADC/SA(忽略 key),关=AI Studio+key)。`Gemini_Image_SA_File` 是 `GsFileUploadConfig`:控制台上传 JSON 到 `data/RHComfyUI/gemini/vertex_sa.json`,配置值是该文件绝对路径;留空走 ADC。`Gemini_Enabled_Models` 留空则不走 Gemini 通道 |
| `MiniMax_Enable` / `MiniMax_BaseURL` / `MiniMax_apikey` / `MiniMax_Enabled_Models` | MiniMax(默认 `https://api.minimaxi.com`,文生图/T2A/H3 视频与图片共用 Base URL 与 Key) |
| `MIMO_Enable` / `MIMO_BaseURL` / `MIMO_apikey` / `MIMO_Enabled_Models` | MiMo TTS(默认 `https://api.xiaomimimo.com/v1`) |
| `FishAudio_Enable` / `FishAudio_BaseURL` / `FishAudio_apikey` / `FishAudio_Enabled_Models` | Fish Audio TTS/ASR(默认 `https://api.fish.audio`) |
| `Seedance_Enable_{ark,runninghub}` + `Seedance_BaseURL_{ark,runninghub}` + `Seedance_apikey_{ark,runninghub}` | Seedance / Seedream 内置供应商凭证(总开关第 1 项,Base URL 第 2 项,默认官方地址;网关凭证在外部插件自己的面板) |
| `OpenAI_Image_Providers` | OpenAI 兼容供应商池(重复组,每行一家含独立 `base_url` / `weight`;见 13 章;增删/改映射/改权重后需 `rh 刷新供应商`) |
| `TX_AIArt_Enable` / `TX_AIArt_BaseURL` / `TX_AIArt_secret_id` / `TX_AIArt_secret_key` / `TX_AIArt_region` | 腾讯云混元扩图(`tx_aiart`);Base URL 默认 `https://aiart.tencentcloudapi.com`(反代时 TC3 签名仍用官方 host,不强覆 HTTP `Host` 头),region 默认 `ap-guangzhou` |

**PLUGIN_CONFIG(plugin_config.py)— 插件行为**

| 键 | 用途 |
|---|---|
| `Channel_Concurrency` / `RH_Channel_Concurrency` | 非 RH 供应商并发上限（默认 100）与 RH 共享池并发上限（默认 1，改配置原地热更新，见 05 章 5.4） |
| `FG_Reserved_Slots` | 前台预留并发槽数（默认 0=自动 `max(1, limit // 3)`，仅 `limit >= 2` 生效；约束 `dispatch_priority > 0` 后台任务不占满通道，见 05 章 5.4） |
| `Dispatch_Timeout` | 单任务超时预算(秒,默认 3600,0=不限;覆盖排队+执行全程,超时退款,见 05 章 5.1) |
| `Dry_Run` | 全局干跑(拦截**全部**模型出站请求,抛 `DryRunInterrupt` 终止并退款;改完即生效) |
| `Load_Balance_Mode` / `Failure_Threshold` | 全模态负载均衡策略 / 熔断阈值(每次决策实时读取,改完即生效) |
| `Default_Point` | 新用户初始积分 |
| `Draw_Point` / `Edit_Image_Point` / `Music_Point` / `Speech_Point` / `Video_Point` | 各任务兜底价格(模型自带 point_cost 优先;按参数分档计费用模型的 `estimate_cost()` 钩子) |

规则:
- 模型可用性由 `required_config` / `requirements` 引用这些键,缺失自动
  标不可用并给出人话原因;
- 新上游的配置键加在 SERVICE_CONFIG 并配 `GsDivider` 分组;
- 读配置一律 `SERVICE_CONFIG.get_config(key).data`,不要缓存到模块级
  (网页控制台改完要即时生效)。

## 9.4 凭证热更新(redline:中途改 key 不要重启)

用户经常在 Web 控制台改完 `RH_apikey` / `Seedance_apikey_ark` /
`ComfyUI_BaseURL` 之类就直接复用,要求**不重启进程**就生效。下面是
每个后端的现状与写法约束,违反会出现 `LocalProtocolError: Illegal
header value b'Bearer '` 或旧 URL 持续报错。

| 后端 | 凭证来源 | 实现 | 是否热更新 |
|---|---|---|---|
| `mimo` | `MIMO_apikey` | `@property api_key` 直接读 `SERVICE_CONFIG` | ✅ 每次请求即时 |
| `minimax` | `MiniMax_apikey` | `@property api_key` 直接读 `SERVICE_CONFIG` | ✅ 每次请求即时 |
| `gpt-image-2` | `OpenAI_Image_apikey` / `BaseURL` | `api_key` 用懒加载 + `refresh_config()` | ✅ executor 入口每次 `refresh` |
| `rh_app` | `RH_apikey` + `RH_App_Enabled_Apps` | `@property api_key`;启用列表每次 `check_available`/`invoke` 热读 | ✅ 每次请求即时 |
| `comfyui` | `ComfyUI_BaseURL` + `RH_apikey` + `ComfyUI_Enabled_Workflows` | `url` / `server_address` / `api_key` 全 `@property`;启用列表每次 `check_available`/`invoke` 热读 | ✅ 每次请求即时 |
| `seedance` | `Seedance_apikey_*` + `Seedance_BaseURL_*` | provider 用 `update_credentials()` | ✅ `SeedanceProviderChannel._get_provider` 每次比对新旧值再热更新 |
| `openai_image` 供应商池 | `OpenAI_Image_Providers` 行内 key/url | `credentials_resolver` 每请求实时解析 | ✅ 凭证即时;增删供应商/改映射需 `rh 刷新供应商` |
| `gemini_image` | `Gemini_Image_*` | 全 `@property` 直读 | ✅ 每次请求即时 |
| `tx_aiart` | `TX_AIArt_secret_id` / `TX_AIArt_secret_key` / `TX_AIArt_region` | `@property` 直读 | ✅ 每次请求即时 |
| 负载均衡器 | PLUGIN_CONFIG `Load_Balance_Mode` / `Failure_Threshold` | `config_resolver` 每次决策实时读 | ✅ 改完即生效 |

### 红线:不要在 `__init__` 里把 `api_key` 存成实例属性

❌ 反例(老 rh_app/api.py,2026-07 修):

```python
def __init__(self) -> None:
    self.api_key = SERVICE_CONFIG.get_config("RH_apikey").data  # 启动时是空就永远是空
```

✅ 正例一: `@property` 直接读配置(`mimo` / `minimax` / `rh_app` 用法)

```python
@property
def api_key(self) -> str:
    """动态读取,避免单例把空 key 缓存到进程退出"""
    return SERVICE_CONFIG.get_config("RH_apikey").data or ""
```

✅ 正例二: 懒加载 + `refresh_config()`(`gpt-image-2` 用法)

```python
def __init__(self) -> None:
    self._api_key: Optional[str] = None  # sentinel,首次访问才读


@property
def api_key(self) -> str:
    if self._api_key is None:
        self._api_key = SERVICE_CONFIG.get_config("OpenAI_Image_apikey").data or ""
    return self._api_key


def refresh_config(self) -> None:
    self._api_key = None  # 下次访问重读
```

executor 在 `check_available()` / `execute()` 入口先调 `refresh_config()`。

✅ 正例三: 显式 `update_credentials()`(`seedance` 用法)

provider 内部存 `self.api_key`,但保留 `update_credentials()`;
`SeedanceProviderChannel` 的 provider 缓存按"凭证是否变了"决定要不要调:

```python
cached = self._cached
if cached is not None:
    old_key, old_url = cached.api_key, cached.base_url
    if old_key != creds.api_key or old_url != creds.base_url:
        cached.update_credentials(api_key=creds.api_key, base_url=creds.base_url, dry_run=dry_run)
    return cached
```

### URL 也算"凭证派生字段"

`comfyui/api.py` 的 `self.url` / `self.server_address` 历史上是
`__init__` 里算好的,RunningHub 模式下还是 `f".../proxy/{api_key}"`
拼出来的。修了 base_url / api_key 之后 URL 必须**也跟着重算** —— 否则
会带着旧 host / 旧 proxy 路径继续打。ComfyUIAPI 现在把这四个字段
(`is_runninghub` / `api_key` / `url` / `server_address`)全改成
`@property`,每次访问都按当前 config 重算。

### 防御:`Bearer ` 不能进 httpx 头

老 rh_app 的另一个坑:`_headers()` 拼出 `f"Bearer {self.api_key}"`,
key 是空串就变成 `"Bearer "`(注意后面那个空格),httpx 看到非法头部会
抛 `LocalProtocolError: Illegal header value b'Bearer '`,traceback
直接糊到用户脸上。修法:

```python
def _headers(self) -> Dict[str, str]:
    headers: Dict[str, str] = {"Content-Type": "application/json"}
    if self.api_key:  # 空 key 不要拼 Bearer,让上游按 401/403 报清晰错误
        headers["Authorization"] = f"Bearer {self.api_key}"
    return headers


def _require_api_key(self) -> str:
    """业务入口前置守卫,key 为空时抛友好中文错误而不是 LocalProtocolError"""
    key = self.api_key
    if not key:
        raise RuntimeError("[RHApp] 未配置 RunningHub API Key,请在 Web 控制台配置 RH_apikey 后重试")
    return key
```
