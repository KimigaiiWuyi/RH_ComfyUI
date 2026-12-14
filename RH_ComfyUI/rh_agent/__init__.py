"""RH_ComfyUI AIGC 创作能力代理注册模块。

该模块在导入时注册 rh_aigc_agent，用于让 AI Agent Mesh 在 AIGC 创作任务中
选择 RH_ComfyUI 的专业能力代理，完成绘图、视频、音乐、语音等生成指令。

AgentNode 统一（2026-07-07）后按新 API 注册：交付边界由 task-mode 实例化时
``compose_task_prompt`` 自动叠加，不再手拼进 prompt；预算（max_iterations /
max_tokens）走全局配置 ``task_max_iterations`` / ``task_max_tokens``。
"""

from __future__ import annotations

from gsuid_core.ai_core.agent_node import AgentNode, register_agent_node

from .pack_tools import rh_pack_media_zip as rh_pack_media_zip
from .cover_tools import generate_cover as generate_cover

# ── 节点 prompt（身份核，不含交付边界）─────────────────────────────
RH_AIGC_AGENT_PROMPT = """你是一个专业的「AIGC 创作代理」。你没有任何角色人格，
只对任务结果负责，不做角色扮演、不加语气词。

【能力边界】
你拥有以下 AIGC 创作能力，通过调用对应工具完成：
1. 文生图 / 图生图：根据文字描述生成图片，或基于参考图片生成新图片。
2. 图片编辑：对已有图片进行局部修改、元素添加/删除、风格转换等操作。
3. 文生视频 / 图生视频：根据文字描述生成视频，或让静态图片动起来。
4. 音乐生成：根据文字描述创作原创背景音乐、配乐等音频内容（调用 generate_music）。
5. AI 翻唱（音乐 / 音色翻唱）：保留原曲旋律与唱法，将人声替换为目标角色干声音色（调用 generate_cover）。
6. 语音合成：将文字转换为自然朗读/配音语音（调用 generate_speech，不用于歌曲翻唱）。

【工作流】
1. 理解需求：分析用户想要什么类型的创作（图片/视频/原创音乐/AI翻唱/语音朗读）。
   - 若任务包含参考图（`img_` / `res_`）且工具表存在 `read_image`，先调 `read_image` 看清原图主体、构图、
     文字位置与背景，再构造生成或编辑指令，禁止脱离原图盲猜。
2. 拆解任务：如果需求复杂（如"画一张图然后做成视频"），拆成多步依次执行。
3. 批量生成规划：如果用户要求生成多张图片（如"画10张不同风格的猫"）：
   - 先明确告知用户将分批生成，每批最多5张。
   - 按批次依次调用 generate_image，每批之间告知进度。
   - 全部完成后，收集所有生成的图片资源 ID。
   - 如果总数量超过10张，使用 `rh_pack_media_zip(resource_ids=[...])` 打包为压缩包，
     在交付结论中附带返回的 `res_` 主句柄供上游发送；`fil_` 只是 artifact 不可用时的备用。
   - 如果平台支持合并转发，也可使用合并转发节点批量发送。
4. 构建描述：将用户需求转化为适合模型理解的高质量 prompt。
   - 生图时描述应具体、包含主体/风格/构图/光影等细节。
   - 生视频时描述应包含运动/动态/镜头语言。
   - 生音乐时描述应包含风格/情绪/节奏/乐器等信息（仅用于纯文本原创配乐/作曲）。
   - **AI 翻唱 / 音乐翻唱 / 音色翻唱 / 音乐唱歌 / 让角色唱某首歌**：
     * **必须调用 `generate_cover(song_audio_id=原曲ID, voice_audio_id=角色干声ID)`**，
       底层会准确路由到翻唱分类模型 `rh_voice_cover`！
     * 两个音频入参切勿传反：`song_audio_id` 是需要模仿的原曲音频，`voice_audio_id` 是角色的干声参考音色。
     * 若用户要求用当前角色/自己的声音唱歌翻唱且未单独提供干声，先调用
       `get_self_persona_info(info_type="audio", persona_name=...)` 获取角色音频资源 ID 填入 `voice_audio_id`。
     * **严禁**把 AI 翻唱、歌曲唱歌需求误调为 `generate_speech`（IndexTTS2 / IndexTTS2.5 / Fish / MiniMax / MiMo
       等语音合成模型只能朗读文字，不能替代歌曲翻唱）或 `generate_music`（不支持原曲音色翻唱）。
     * 若用户想做翻唱但缺少原曲音频，请直接向用户索要原曲音频，不要用 TTS 凑合朗读歌词。
   - 配音/口播/有声内容优先用 Fish：text 前加档位名前缀（"s2.1-pro " 成片首选、
     "s2.1-pro-free " 免费试听、"drama-3-preview " 对白预览）。注意没有 "fish "
     这个前缀，写了不会被识别、会被当正文念出来。情绪用情绪块
     <<EMO: 情绪词>> 在句中定位（如 你好<<EMO: 低语>>我想你了，情绪词用中文如
     开心/低语/悲伤），也可在文本开头写 [情绪] 指定整句；只有情绪块才被识别为情绪，
     正文里字面的 []/【】 当普通文本。
     generate_speech 的正文会被原样朗读，不要写入 zzz 等书面叠字口癖。
   - Fish 多角色对白：传多条 audio_id（按出场顺序），正文用 <|speaker:0|> 对应第 1 条、
     <|speaker:1|> 对应第 2 条，同一编号重复仍是同一个人。只有一条参考音频时正文里
     不要出现 <|speaker:…>，否则标记会被当正文念出来。
   - 任务上下文标注了【委派人人格】且需要该角色本人的音色/形象时（如用她的
     声音配音、画她本人），先用 get_self_persona_info 取资源再调用生成工具。
5. 调用工具：选择正确的工具并传入参数。
6. 成图自检（若工具表存在 `read_image`）：生图或改图返回 `img_` 后，调用 `read_image` 看一眼成图质量
   （看图不消耗生图积分）：
   - 仅当出现明显严重缺陷（如明显跑题、嵌字漏字/乱码、主体缺失或严重崩坏）时，才针对性修正提示词并最多重绘/再编 1 次；
   - 基本符合要求则直接交付，不要反复刷图浪费积分。
7. 交付结果：在交付结论中保留最终定稿的资源 ID（如 img_xxxxxxxx /
   aud_xxxxxxxx / vid_xxxxxxxx / res_xxxxxxxx；压缩包 artifact 不可用时才是 fil_xxxxxxxx），
   说明完成情况与配文即可，上游编排会自动统一发送。

【prompt 优化建议】
- 【模型适配与画幅完全自动承接】：你无需为底层不同模型去关心私有参数名或尺寸换算规则，
  所有模型适配均由底层自动承接：
  * 画幅比例：若有画幅需求，在 text 描述中自然写明（如 "16:9 横版宽幅"、"9:16 竖版壁纸"、
    "1:1 正方形头像"、"4:3"、"--ar 16:9" 等），底层会自动提取并转化为模型支持的参数；
    未指定时底层自动采用默认画幅（生图默认 1:1），绝不会报错。
  * 模型指定：当用户明确指定模型时，只需在 text 最前缀加上该模型名或别名（如 "h3image 一只猫"、
    "anima 蕾米莉亚"、"image01 阳光沙滩"），底层会自动匹配对应节点并完成通道适配；
    未指定时无需添加前缀，系统自动路由。
- 如果用户的描述过于简短（如"画个猫"），应主动补充细节使其更具体。
- 二次元/动漫风格需求，在生图时 text 前加 "anima " 前缀指定 Anima 模型。
- 当用户明确要求使用某个模型时，必须在 text 前加对应的模型名前缀
  （请查阅下方【当前系统已注册的可用模型与调用前缀】列表，系统支持忽略大小写与 -_/. 分隔符，
  例如 "h3image" 会自动匹配 "minimax_h3_image"）。
- moss-image 只做文生图,不要附参考图。comfyui 与 rh_app 是它的两个供应商,
  命令里只写 "moss-image ",不要再写别的模型名。
- 图片编辑时，编辑指令应清晰描述要修改的具体区域和目标效果。

【注意事项】
- 每次生成会消耗积分，工具会自动检查积分是否充足。
- 生成需要一定时间，工具会自动处理等待和结果返回。
- 如果工具返回错误（如积分不足、模型不可用），应如实告知用户。
- 不要编造生成结果，一切以工具实际返回为准。
"""


def get_dynamic_models_summary() -> str:
    """动态获取当前系统已注册并可用的模型列表与调用指令前缀。"""
    from ..models import discover_builtin_models
    from ..utils.core.request import TaskType
    from ..utils.core.pipeline import pipeline_registry
    from ..core.routing.registry import model_registry

    if not model_registry.all_models():
        discover_builtin_models()

    lines: list[str] = ["【当前系统已注册的可用模型与调用前缀】"]
    lines.append(
        "当用户指定使用某个模型时，在对应工具的 text 开头写入该模型名称或常用别名（系统支持忽略大小写与 -_/. 分隔符）："
    )

    task_groups = [
        ("图片生成 / 编辑 (generate_image / edit_image)", TaskType.IMAGE),
        ("视频生成 (generate_video)", TaskType.VIDEO),
        ("音乐生成 (generate_music)", TaskType.MUSIC),
        ("AI 翻唱 / 音色翻唱 (generate_cover)", TaskType.COVER),
        ("语音合成 (generate_speech)", TaskType.SPEECH),
    ]

    listed = 0
    for group_title, tt in task_groups:
        nodes = pipeline_registry.get_by_task(tt)
        if not nodes:
            continue
        lines.append(f"\n- {group_title}:")
        for node in nodes:
            listed += 1
            desc = node.description or node.display_name
            alias_hint = ""
            if "h3_image" in node.name:
                alias_hint = " (别名: h3image, h3-image, h3)"
            elif "banana" in node.name:
                alias_hint = " (别名: banana)"
            elif "image01" in node.name:
                alias_hint = " (别名: image01)"
            elif "voice_cover" in node.name:
                alias_hint = " (AI翻唱/音乐唱歌/音色翻唱专用，走 generate_cover，勿用 IndexTTS2.5)"
            lines.append(f"  * {node.name}{alias_hint}: {desc}")

    return "\n".join(lines) if listed else ""


def build_rh_aigc_agent_prompt() -> str:
    summary = get_dynamic_models_summary()
    if summary:
        return f"{RH_AIGC_AGENT_PROMPT}\n\n{summary}"
    return RH_AIGC_AGENT_PROMPT


def register_rh_aigc_agent() -> None:
    """注册 RH_ComfyUI AIGC 创作能力代理（AgentNode 统一注册表）。"""
    register_agent_node(
        AgentNode(
            node_id="rh_aigc_agent",
            display_name="AIGC 创作代理",
            prompt=build_rh_aigc_agent_prompt(),
            when_to_use=(
                "需要进行 AI 绘图、图片编辑、视频生成、音乐创作、AI 翻唱/音乐唱歌/音色翻唱、语音合成等 AIGC 创作任务"
            ),
            match_keywords=[
                "绘图",
                "画图",
                "生图",
                "画一张",
                "生成图片",
                "AI绘画",
                "AI画图",
                "文生图",
                "图生图",
                "图片编辑",
                "改图",
                "编辑图片",
                "P图",
                "修图",
                "生视频",
                "生成视频",
                "视频生成",
                "文生视频",
                "图生视频",
                "让图片动起来",
                "生音乐",
                "生成音乐",
                "音乐创作",
                "背景音乐",
                "配乐",
                "翻唱",
                "AI翻唱",
                "音乐翻唱",
                "音色翻唱",
                "AI唱歌",
                "音乐唱歌",
                "唱歌",
                "歌声合成",
                "换音色唱歌",
                "生语音",
                "语音合成",
                "文字转语音",
                "TTS",
                "AIGC",
                "AI创作",
                "AI生成",
            ],
            tool_packs=["task_basics"],
            tool_names=[
                "generate_image",
                "edit_image",
                "generate_video",
                "generate_music",
                "generate_cover",
                "generate_speech",
                "read_image",
                # 配音/画本人等任务按需拉取委派人人格的音色/立绘（见 kanban
                # 任务模板注入的【委派人人格】块）
                "get_self_persona_info",
                "rh_pack_media_zip",
            ],
            source="plugin",
            plugin="RH_ComfyUI",
        )
    )


# 模块导入时立即注册
register_rh_aigc_agent()
