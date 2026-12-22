# ark_audio — 火山方舟音频生成后端（Doubao-Seed-Audio-1.5）

封装火山方舟 `POST /api/v3/contents/generations` 同步音频生成接口与 `POST /api/v3/files`（`purpose=voice`）音色注册接口。

- **凭证复用**：共用火山方舟 ARK 配置（`Seedance_Enable_ark`、`Seedance_BaseURL_ark`、`Seedance_apikey_ark`、`Seedance_Enabled_Models`）。
- **支持任务**：文生音频、多模态参考生音频（TA2A / TI2A / TV2A / TAV2A）、音频分轨（最多 6 轨）、视频翻配（30 语种、自定义字幕 / 术语词、人声增强）。
- **计费**：按响应 `usage.duration_ms` 精确折算积分（1 元 = 100 积分），详见 `utils/mappers/seed_audio_billing.py`。
