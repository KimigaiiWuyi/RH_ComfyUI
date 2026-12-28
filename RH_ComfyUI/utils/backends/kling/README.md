# backends/kling — 可灵视频与图片

**不是 Adapter**(不进 backend_registry)。每个模型在 `channel_bindings()` 里挂
`KlingChannel`,通道名 `kling`,`weight=5`。同一账号共用在途计数。

| 文件 | 职责 |
|---|---|
| `catalog.py` | 视频 8 个、图片 4 个模型 id。纯数据 |
| `config.py` | 控制台键,每次调用现读 |
| `auth.py` | API Key,或 Access Key + Secret Key 的 JWT |
| `billing.py` | 官方人民币原价刊例 × 100 积分,向上取整 |
| `draft.py` | 4.5 Preview 样片/正片参数读取、14 天有效期校验与通道钉扎 |
| `payload.py` | 按模型能力选路径并校验 |
| `parse.py` | `succeeded` / `succeed` 两种终态,提取 `outputs[].id` / `expires_at` / `output_duration` |
| `api.py` | 创建、轮询、下载。POST 前写 wire |
| `channel.py` | 启用、勾选、并发闸 |

视频菜单对应 `kling-4.5-preview` / `kling-4.0` / `kling-4.0-flash` / `kling-3.0-turbo` /
`kling-3.0` / `kling-o1` / `kling-2.6` / `kling-2.5-turbo`。`kling-3.0` 在无参考视频、
主体和第三张图时走文生或图生;否则走 `/omni-video/kling-3.0-omni`。

`kling-4.5-preview` 四路分发:纯提示词走 `/text-to-video/kling-4.5-preview`(比例支持
`adaptive`/`16:9`/`9:16`/`1:1`/`4:3`/`3:4`/`21:9`,默认 `adaptive`);图生走
`/image-to-video/kling-4.5-preview`,支持「首尾帧」(`first_frame` + 可选 `last_frame`,
1~2 张,不传纵横比)与「多图参考」(`refer_image`,1~9 张,支持 `settings.aspect_ratio`,
`frame_mode=reference` 或 `auto` 且 3~9 张触发,首尾帧与多图参考不可混用);传入 `draft_task_id`
走 `/draft-to-video/kling-4.5-preview`(固定 `1080p`,不传提示词/素材/时长/比例/`prompt_mode`)。
时长 3~45 秒,分辨率 `480p`(样片)/`1080p`(正片),提示词按英文 ≤52000 / 非英文 ≤22000 加权计长,
支持 `prompt_mode` (`director`/`precision`)。480p 样片生成成功后返回 `outputs[].id` 作为
`draft_id`(14 天有效,也兼容按任务号反查),按原价刊例 480p ¥0.4/s、1080p ¥1.5/s 独立计费。

4.5 Preview 图生额外接受 `ordered_content`(只收图片项;视频/音频项直接拒绝):
media/item 的 `role` 取 `first_frame`/`first`、`last_frame`/`last` 或
`reference`/`refer`/`refer_image`(大小写不敏感)。首尾帧模式下按角色归位 ——
显式首帧/尾帧各占其位(与书写顺序无关,各最多 1 张),无角色图按序补空位(先首后尾),
不支持仅传尾帧。`frame_mode` 规则:`reference` 强制多图参考;`first_last` 强制首尾帧
(>2 张报错);`auto` 下带关键帧角色即按首尾帧(>2 张报错,不静默滑入多图参考),
否则显式 refer 角色或 ≥3 张走多图参考。`ordered_content` 里的图片是权威来源:
OC 有图时扁平 `images` 被忽略(画布侧本来就双写两份)。OC 图片的 URL 只接受
二进制 data、`data:` URI 或可访问的 http(s) URL,其余方案(`asset://`、相对路径等)拒绝。

`KlingChannel._prepare_submit(request) -> KlingSubmit` 是 async 钩子:
默认调 `prepare()` 组装;外部兼容供应商继承 `KlingChannel` 时可覆写它,
在组装前后按需预处理输入媒体(如把 base64 转存成 URL)再返回 `KlingSubmit`。

`kling-4.0` 三路分发:纯提示词走 `/text-to-video/kling-4.0`;只带关键帧图片走
`/image-to-video/kling-4.0`(首帧/中间帧/尾帧,合计 ≤10 且 ≤ 时长+1,不传纵横比);
带 refer 图、参考视频、主体、音色,或文生选了 `adaptive` 宽高比,走
`/omni-video/kling-4.0`(素材合计 ≤15:图 ≤10 / 视频 ≤5 且 base 只能 1 段 /
主体 ≤7 / 音色 ≤3)。图片角色默认按位置(首图首帧、末图尾帧、其余中间帧),
`params["frame_roles"]` 逐张指定 `first/middle/last/refer`。素材 id 编成
`image_N` / `video_N` / `element_N` / `voice_N`,提示词里 `@` 引用。
4.0 没有 audio / multi_shot 字段,声音写进提示词;提示词按英文 ≤26000 /
非英文 ≤11000 加权计长。

4.0 计费:无输入视频 720p ¥1.0/s、1080p ¥1.5/s;有输入视频 720p ¥0.6/s、
1080p ¥0.9/s,计费秒数 = 输入 > 输出 ? 输入+输出 : 输出×2。输入视频总秒数
读 `input_video_duration` 参数或参考视频自带时长,都没有按 5 秒/段估。

图片菜单对应 `kling-image-3.0` / `kling-image-o1` / `kling-image-common`(通用)
/ `kling-image-2.1`。通用的 `task_mode` 为 `expand`(扩图)或 `subject`(主体补全)。

`/image-to-video/kling-3.0` 的官方页面这次没有取到。字段按同系列图生接口:
`contents` 为提示词、首帧、可选尾帧;`settings` 含声音、多镜头、清晰度和时长,
不带纵横比。

鉴权:有 API Key 就用 `Authorization: Bearer <API Key>`。只有 AK/SK 时签
HS256 JWT。都空则不写这个头。

任务号存成 `v:` / `ig:` / `io:` / `im:` / `ex:` / `ms:` 加上游 id。
`resume_poll` 只按这个前缀继续查,不重新创建,也不挂远程取消。

控制台键:`Kling_Enable` / `Kling_Enabled_Models` / `Kling_API_Key` /
`Kling_Access_Key` / `Kling_Secret_Key` / `Kling_Endpoint` /
`Kling_Max_Concurrency`。默认关闭。默认域名 `https://api-beijing.klingai.com`。

`check_available` 零网络。参考视频只接受 URL,不代为发布。

测试:`tests/test_kling.py`、`tests/test_kling_billing.py`。
