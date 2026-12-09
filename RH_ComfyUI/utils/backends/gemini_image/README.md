# backends/gemini_image — Gemini 生图通道(google-genai SDK)

**不是 Adapter**(不进 backend_registry)。`GeminiImageChannel` 是 banana1 /
banana2 / banana2.1 / banana2.lite / banana3 / banana_pro 共用的供应商通道,走官方 google-genai SDK 的
`models.generate_content`,不手拼 REST/鉴权。不要用 Interactions:
它会把模型改写成 `…-agent`,参考图会被 400 拒。

| 文件 | 职责 |
|---|---|
| `api.py` | `GeminiImageAPI`:配置全 `@property` 直读(热更新);双模构建 Client;`generate_content` 取图 |
| `channel.py` | `GeminiImageChannel`:守卫用 `is_configured()`(Vertex 合法无 key);错误翻译成可重试 `ChannelError` |

双模(显式开关 `Gemini_Image_Use_Vertex`,SDK 限制 project 与 api_key 互斥):
- 关(默认)= AI Studio → `Client(api_key=Gemini_Image_apikey)`;
- 开 = VertexAI → `Client(vertexai=True, project, location)`,鉴权走 ADC 或
  控制台上传的服务账号 JSON(`Gemini_Image_SA_File`,保存为
  `data/RHComfyUI/gemini/vertex_sa.json`),忽略 api_key。留空走 ADC。
- 模型 ID 两边相同(`gemini-3.1-flash-image` / `gemini-3-pro-image` /
  `gemini-nano-banana-2.1` / `gemini-nano-banana-3` 等)。开关只换 Client,不改 `generate_content` 的 model。

维护须知:
- **通道内一切凭证守卫用 `is_configured()`,不要按 `api_key` 判**(Vertex 无 key);
- `Gemini_Image_BaseURL` 位于启用开关之后(第 2 项),默认官方地址 `https://generativelanguage.googleapis.com`
  (默认值与留空均直连官方);改为自定义反代/中转地址时,SDK 经 `http_options.base_url`
  改道并在其后拼 `/v1beta/...`(`api_version` 不变),**仅 AI Studio 模式生效**
  (Vertex 有自己的端点体系,套上去会打歪);
- 新请求从 `generate_content` 的 `candidates[0].content.parts[].inline_data` 取图;
  旧 interaction 续跑仍走 `_find_image`(outputs / steps);
- 客户端不设 HTTP 硬超时(掐断统一交给 `Dispatch_Timeout` 预算的取消传播);
  `X-Server-Timeout` 服务端提示头按 `Dispatch_Timeout` 秒数手填(0=不限时回落 1800s),
  防止上游服务端在默认时限内提前放弃重请求;
- Nano Banana 3 仍走 `generate_content`。`background` / `task` / `responseFormat` /
  `imageMetadata` 是 SDK 类型尚未覆盖的 v1beta 扩展,经 `HttpOptions.extra_body`
  递归合入;带遮罩元数据时会完整重写 `contents`,不要只追加局部 part。
  多产物统一由 `generate_outputs()` 返回 `GeminiGeneratedOutput`,mapper 负责图层、
  SVG 与多图命名;Pillow 处理必须 `asyncio.to_thread`。外部插件若复用
  `gemini_flash_image_mapper` 接 banana3,客户端必须实现 `generate_outputs()`;
  否则直接 TypeError,禁止静默退化成普通单图而丢掉 upscale/SVG/遮罩参数。
- 详细文档见 `.agents/skills/rh-comfyui-development/references/12-provider-channels-and-gemini.md`;
- 测试:`tests/test_gemini_image.py`。
