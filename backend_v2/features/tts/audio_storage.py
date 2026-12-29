"""声明合成音频二进制文件的存储端口。

`SpeechService` 仅通过本抽象基类落盘、读取和删除音频字节，不直接触碰本地
文件系统；生产实现由 `local_audio_storage.py` 提供，测试可替换为内存替身。
"""

from abc import ABC, abstractmethod


class AudioStorage(ABC):
    """音频二进制文件存储端口。"""

    @abstractmethod
    async def save_audio(
        self,
        character_id: str,
        cache_key: str,
        file_extension: str,
        audio_bytes: bytes,
    ) -> str:
        """持久化音频字节并返回相对存储根目录的路径。"""

    @abstractmethod
    async def read_audio(self, relative_path: str) -> bytes | None:
        """按相对路径读取音频字节；文件缺失或为空时返回 None。"""

    @abstractmethod
    async def delete_audio(self, relative_path: str) -> bool:
        """按相对路径删除音频文件；返回是否实际删除了文件。"""
