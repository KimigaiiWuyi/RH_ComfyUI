# doubao_tts — 豆包语音合成大模型 3.0（Doubao-Seed-TTS-3.0）

封装火山引擎语音合成 3.0 HTTP 单向流式接口（`POST /api/v3/text-to-speech/{voice_id}/streaming`）与声音复刻注册接口（`POST /api/v3/tts/voice_clone`）。

- **凭证配置**：`Doubao_TTS_Enable`、`Doubao_TTS_BaseURL`、`Doubao_TTS_Enabled_Models`、`Doubao_TTS_apikey`（控制台 `X-Api-Key`）。
- **核心能力**：82 个中英文行内情感/副语言标签（`fidelity_boost=true` 为 36 闭集，`false` 为 82 全集）、自然语言 `instructions`、100+ 语种与 17 种中文方言、`dialect_boost`、`similarity_boost`、字词级字幕对齐（`enable_subtitle`）、SSML、发音词典、多轮 `session_id`。
- **计费**：1.5 元 / 万字符 = 150 积分 / 万字符（1 汉字计 2 字符，其余计 1 字符；SSML 标签计入字符），详见 `utils/mappers/doubao_tts3_billing.py`。
