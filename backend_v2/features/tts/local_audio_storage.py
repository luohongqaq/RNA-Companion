"""基于本地文件系统的音频原子落盘存储实现。

将合成后的音频按 `{root_dir}/{character_id}/{cache_key}.{ext}` 组织存放。
写入时先落盘到同目录临时文件再原子替换目标文件，防止进程中断留下半截损坏音频；
所有阻塞磁盘操作均通过线程池执行，避免阻塞异步事件循环。
"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from uuid import uuid4

from .audio_storage import AudioStorage

# 只保留安全的文件名字符，避免角色标识或扩展名带入路径分隔符。
_SAFE_SEGMENT_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")


def _validate_segment(value: str, label: str) -> str:
    """校验单段路径名称合法，禁止路径分隔符与目录跳转。"""
    cleaned = value.strip()
    if not cleaned or cleaned in {".", ".."} or not _SAFE_SEGMENT_PATTERN.match(cleaned):
        raise ValueError(f"非法的{label}：{value!r}")
    return cleaned


class LocalAudioStorage(AudioStorage):
    """本地目录音频原子存储实现。

    Args:
        root_dir: 音频缓存根目录（通常为 `data_dir / "tts_cache"`）。
    """

    def __init__(self, root_dir: Path) -> None:
        """绑定本地音频缓存根目录。"""
        self._root_dir = root_dir.resolve()

    @property
    def root_dir(self) -> Path:
        """解析后的音频缓存根目录。"""
        return self._root_dir

    async def save_audio(
        self,
        character_id: str,
        cache_key: str,
        file_extension: str,
        audio_bytes: bytes,
    ) -> str:
        """将音频字节原子写入本地缓存目录并返回相对路径。

        Args:
            character_id: 所属角色标识。
            cache_key: 确定性缓存键。
            file_extension: 不含点号的音频扩展名（如 `wav`、`ogg`）。
            audio_bytes: 非空音频二进制内容。

        Returns:
            使用正斜杠拼接的相对路径（如 `kizuna/<cache_key>.wav`）。
        """
        if not audio_bytes:
            raise ValueError("音频内容不能为空。")
        safe_character = _validate_segment(character_id, "角色目录名")
        safe_key = _validate_segment(cache_key, "缓存键")
        safe_ext = _validate_segment(file_extension.lstrip(".").lower(), "音频扩展名")

        relative_path = f"{safe_character}/{safe_key}.{safe_ext}"
        target_path = self._resolve_safe_path(relative_path)
        await asyncio.to_thread(self._write_atomically, target_path, audio_bytes)
        return relative_path

    async def read_audio(self, relative_path: str) -> bytes | None:
        """按相对路径读取本地缓存音频。

        Args:
            relative_path: 相对缓存根目录的路径。

        Returns:
            音频字节内容；文件不存在或为空文件时返回 None，便于上层触发重新合成。
        """
        target_path = self._resolve_safe_path(relative_path)
        return await asyncio.to_thread(self._read_if_valid, target_path)

    async def delete_audio(self, relative_path: str) -> bool:
        """按相对路径删除本地缓存音频文件。

        Args:
            relative_path: 相对缓存根目录的路径。

        Returns:
            文件原本存在且成功删除返回 True，文件本就不存在返回 False。
        """
        target_path = self._resolve_safe_path(relative_path)
        return await asyncio.to_thread(self._unlink_if_exists, target_path)

    def _resolve_safe_path(self, relative_path: str) -> Path:
        """将相对路径解析为根目录下的绝对路径，防止路径穿越。"""
        cleaned = relative_path.strip().replace("\\", "/")
        if not cleaned or cleaned.startswith("/"):
            raise ValueError(f"非法的音频相对路径：{relative_path!r}")
        resolved = (self._root_dir / cleaned).resolve()
        if not resolved.is_relative_to(self._root_dir) or resolved == self._root_dir:
            raise ValueError(f"音频路径越界：{relative_path!r}")
        return resolved

    @staticmethod
    def _write_atomically(target_path: Path, audio_bytes: bytes) -> None:
        """先写入同目录临时文件再原子替换，避免留下半截损坏文件。"""
        target_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = target_path.parent / f".{target_path.name}.{uuid4().hex}.tmp"
        try:
            temp_path.write_bytes(audio_bytes)
            os.replace(temp_path, target_path)
        except Exception:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _read_if_valid(target_path: Path) -> bytes | None:
        """读取有效非空文件；缺失或空文件返回 None。"""
        if not target_path.is_file():
            return None
        data = target_path.read_bytes()
        return data if data else None

    @staticmethod
    def _unlink_if_exists(target_path: Path) -> bool:
        """删除存在的文件；文件不存在时静默返回 False。"""
        if not target_path.is_file():
            return False
        target_path.unlink(missing_ok=True)
        return True
