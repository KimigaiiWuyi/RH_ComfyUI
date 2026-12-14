"""CoverGenerationBase — 翻唱 / 音乐音色翻唱模态基类

翻唱需要两路语义不同的音频输入:
- ``source_audio``(原曲音频):需要模仿旋律与唱法的原曲;
- ``reference_audio``(角色干声):提供目标翻唱音色的纯净人声参考。

兼容策略:
- 首选直接传入 ``source_audio`` + ``reference_audio``;
- 若调用方通过 ``audio_refs`` 传入两条音频(按 role 标记或按顺序 [原曲, 干声]),
  或用 ``audio_payload`` 传原曲,基类会在校验与归一化阶段统一解析。
"""

from __future__ import annotations

from .errors import ValidationError
from .generation import AIGCGenerationBase
from ..schema.types import PortSpec, PortType
from ..schema.request import TaskType, GenerationRequest
from .schema_validator import validate_against_schema

_SOURCE_ROLES = frozenset({"source", "source_audio", "song", "original", "original_song", "music", "track"})
_REFERENCE_ROLES = frozenset({"reference", "reference_audio", "voice", "vocal", "dry_vocal", "timbre", "speaker"})


def resolve_cover_audios(request: GenerationRequest) -> tuple[bytes | None, bytes | None]:
    """无副作用解析翻唱所需的 (原曲音频, 角色干声) 字节对。"""
    source: bytes | None = (
        request.source_audio if isinstance(request.source_audio, bytes) and request.source_audio else None
    )
    reference: bytes | None = (
        request.reference_audio if isinstance(request.reference_audio, bytes) and request.reference_audio else None
    )

    if source is None and isinstance(request.audio_payload, bytes) and request.audio_payload:
        source = request.audio_payload

    if (source is None or reference is None) and request.audio_refs:
        clips: list[tuple[int, str, bytes]] = []
        for idx, ref in enumerate(request.audio_refs):
            data = ref.data
            if isinstance(data, bytes) and data:
                role = (ref.role or "").strip().lower()
                clips.append((idx, role, data))

        used: set[int] = set()
        if source is None:
            for idx, role, data in clips:
                if role in _SOURCE_ROLES:
                    source = data
                    used.add(idx)
                    break
        if reference is None:
            for idx, role, data in clips:
                if idx not in used and role in _REFERENCE_ROLES:
                    reference = data
                    used.add(idx)
                    break
        for idx, _role, data in clips:
            if idx in used:
                continue
            if source is None:
                source = data
                used.add(idx)
            elif reference is None:
                reference = data
                used.add(idx)

    return source, reference


class CoverGenerationBase(AIGCGenerationBase):
    """翻唱(音乐 / 音色翻唱)模态基类"""

    modality: TaskType = TaskType.COVER

    audio_formats: list[str] = ["audio/mpeg", "audio/wav", "audio/ogg", "audio/flac", "audio/mp4"]
    max_audio_bytes: int = 50 * 1024 * 1024

    def base_cover_schema(self) -> dict[str, PortSpec]:
        """模态骨架 schema:原曲音频 + 角色干声两个必填音频口。"""
        return {
            "source_audio": PortSpec(
                type=PortType.AUDIO,
                required=True,
                mime_types=list(self.audio_formats),
                title="原曲音频",
                description="需要模仿翻唱的原曲音频（含原唱旋律，支持 mp3/wav/flac 等）",
            ),
            "reference_audio": PortSpec(
                type=PortType.AUDIO,
                required=True,
                mime_types=list(self.audio_formats),
                title="角色干声",
                description="用于参考音色的角色干声音频（干净人声，支持 wav/mp3 等）",
            ),
        }

    def input_schema(self) -> dict[str, PortSpec]:
        return self.base_cover_schema()

    def normalize(self, request: GenerationRequest) -> GenerationRequest:
        """把 audio_refs / audio_payload 兼容输入归一到 source_audio 与 reference_audio。"""
        request = super().normalize(request)
        source, reference = resolve_cover_audios(request)
        if request.source_audio is None and source is not None:
            request.source_audio = source
        if request.reference_audio is None and reference is not None:
            request.reference_audio = reference
        return request

    def validate(self, request: GenerationRequest) -> None:
        source, reference = resolve_cover_audios(request)
        if not source:
            raise ValidationError(f"{self.display_name} 需要提供原曲音频(source_audio)")
        if not reference:
            raise ValidationError(f"{self.display_name} 需要提供角色干声音频(reference_audio)以确定翻唱音色")
        if len(source) > self.max_audio_bytes:
            mb = len(source) / (1024 * 1024)
            raise ValidationError(
                f"{self.display_name} 原曲音频大小 {mb:.2f}MB 超过上限 {self.max_audio_bytes // (1024 * 1024)}MB"
            )
        if len(reference) > self.max_audio_bytes:
            mb = len(reference) / (1024 * 1024)
            raise ValidationError(
                f"{self.display_name} 角色干声大小 {mb:.2f}MB 超过上限 {self.max_audio_bytes // (1024 * 1024)}MB"
            )
        extra_schema = {
            key: spec for key, spec in self.input_schema().items() if key not in ("source_audio", "reference_audio")
        }
        if extra_schema:
            validate_against_schema(request, extra_schema, model_name=self.name)


__all__ = ["CoverGenerationBase", "resolve_cover_audios"]
