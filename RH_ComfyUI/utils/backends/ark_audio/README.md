# ark_audio — 火山方舟音频生成后端（Doubao-Seed-Audio-1.5）

封装火山方舟 `POST /api/v3/contents/generations` 同步音频生成接口与 `POST /api/v3/files`（`purpose=voice`）音色注册接口。

- **凭证复用**：共用火山方舟 ARK 配置（`Seedance_Enable_ark`、`Seedance_BaseURL_ark`、`Seedance_apikey_ark`、`Seedance_Enabled_Models`）。
- **支持任务**：文生音频（`text_to_audio`）、多模态参考生音频（`reference`：TA2A / TI2A / TV2A / TAV2A）、音频分轨（`separate`，最多 6 轨）、视频翻配（`dubbing`，30 语种、扁平 `custom_subtitle_url` 或多行文本/JSON `glossaries`、人声增强 `dialogue_enhancement`）。
- **外部插件继承范式**：外部插件子类直接继承 `ArkAudioAPI`，只需覆写 `is_configured`、`_require_credentials`、`_generate_url`、`_files_url`、`_check_root_error` 及实例级 `channel_name` / `log_prefix` / `user_error_prefix`；`seed_audio_mapper` 会自动透传 `api.channel_name` 与 `api.log_prefix` 给媒体外链错误处理，`register_voice()` 也会走 `_check_root_error`。
- **计费与后结算**：按响应 `usage.duration_ms` 精确折算积分（1 元 = 100 积分），详见 `utils/mappers/seed_audio_billing.py`；`core/billing/settle.py` 的 `request_from_settle_payload` 会将 `params` 与 wire `content[]` 中的媒体引用（含 `role` / 时长）与文本还原为强类型 `MediaRef` 与 `prompt`，供 `settle_model_cost` 复用。
