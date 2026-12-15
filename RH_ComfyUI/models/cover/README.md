# models/cover

翻唱（音乐 / 音色翻唱）模态模型定义。

- `defs.py`：以编程方式声明翻唱模型与 `ALL_MODELS`，经 `models/__init__.py` 注册进 `model_registry`。
- 输入约定：`source_audio` 为需要模仿的原曲音频，`reference_audio` 为角色干声音色参考。
