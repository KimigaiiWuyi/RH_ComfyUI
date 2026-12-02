# rh_agent — AIGC 创作能力代理模块

## 模块概述

`rh_agent` 是 RH_ComfyUI 插件的 **AI 能力代理注册模块**。模块导入时注册 `rh_aigc_agent` 节点，让 GsCore Agent Mesh 在遇到绘图、视频、音乐、语音等 AIGC 创作任务时，可以把任务委派给本插件的专职执行代理。

当前实现使用 GsCore 统一的 `AgentNode` / `register_agent_node` 注册方式；交付边界不由本模块手写拼接，而是在 task-mode 实例化时由框架 `compose_task_prompt()` 统一叠加。

## 文件结构

```
rh_agent/
├── __init__.py      # 能力代理节点 prompt、模型清单注入与注册
└── pack_tools.py    # 批量媒体资源打包 zip 工具（rh_pack_media_zip）
```

## 核心组件

### 1. `RH_AIGC_AGENT_PROMPT`

定义 AIGC 创作代理的身份核与工作流程：

1. 理解图片 / 视频 / 音乐 / 语音需求。
2. 批量生成时分批调用生成工具。
3. 超过 10 个媒体产物时调用 `rh_pack_media_zip` 打包。
4. 生成后可用 `read_image` 做一次质量自检。
5. 最终只向上游返回结论和资源句柄，不直接向用户发消息。

### 2. `build_rh_aigc_agent_prompt()`

在静态 prompt 后动态追加当前已注册的模型清单与可用调用前缀。模型清单来自 RH_ComfyUI 的运行时 registry，不是写死的文档表。

### 3. `register_rh_aigc_agent()`

模块导入时执行，注册节点：

- `node_id`: `rh_aigc_agent`
- `tool_packs`: `["task_basics"]`
- 显式工具：
  - `generate_image`
  - `edit_image`
  - `generate_video`
  - `generate_music`
  - `generate_speech`
  - `read_image`
  - `get_self_persona_info`
  - `rh_pack_media_zip`

旧的 `pack_to_zip` / `move_file` / `copy_file` 不再挂载。它们操作的是宿主文件系统路径；新工具操作的是 AI 消息链路中的资源句柄。

### 4. `rh_pack_media_zip`

`pack_tools.py` 注册的纯 AI 内部工具，用于把多个资源句柄打成 zip：

- 输入：`img_` / `aud_` / `vid_` / `fil_` / `res_`
- 单次最多 50 个输入资源
- 单卷低于 RM 的 10MB 文件上限，并预留 zip 结构开销
- 最多 3 卷，对齐 `send_message_by_ai(file_ids=...)` 单次最多 3 个文件
- zip 内文件名会去除路径穿越与 `|` 分隔符
- 同名 zip 在工作区原子分配 `_2` / `_3` 等唯一文件名，不覆盖旧文件

交付句柄规则：

1. 在真实 Kanban 任务上下文内，zip 落盘到当前任务的 Artifact Workspace，并登记为 `res_` 文件 artifact；`res_` 是主交付句柄。
2. 无法登记 artifact 时，才把 zip base64 注册为临时 `fil_` RM 句柄作为降级备用。
3. 主人格最终通过 `send_message_by_ai(file_ids=[...])` 发送 zip；`file_ids` 同时支持 `res_` 与 `fil_`。

## 与 GsCore 消息链路的关系

```
主人格
  └─ create_subagent(agent_profile="rh_aigc_agent")
       └─ Kanban 叶子根任务
            └─ run_capability_agent()
                 ├─ generate_image / generate_video / ...
                 │    └─ to_ai 触发器 + MockBot
                 │         └─ bot.send(媒体字节) 被拦截并登记为 img_/aud_/vid_
                 ├─ rh_pack_media_zip
                 │    └─ zip → Artifact Workspace → res_（或降级 fil_）
                 └─ 返回文本结论
       └─ Kanban 交付格式化 artifact 卡 / 媒体句柄提示
            └─ 回灌主人格
                 └─ send_message_by_ai(...) 真正出站
```

## 匹配关键词

节点关键词覆盖：绘图、画图、生图、生成图片、AI 绘画、文生图、图生图、图片编辑、改图、P 图、修图、生视频、生成视频、文生视频、图生视频、生音乐、生成音乐、音乐创作、语音合成、TTS、AIGC 等。

## 触发时机

模块在 Python `import` 时执行 `register_rh_aigc_agent()`。节点只在需要委派时由 Kanban / 能力代理运行器查询，因此注册晚于 planning 初始化也可以被后续任务发现。
