"""读取并按版本原子写回 dotenv 文件。

设置服务提交变更时先比对文件版本，避免旧页面覆盖后续保存的内容。
实现通过临时文件替换原文件，返回保存值和新版本，不修改运行中的模型客户端。
"""

import asyncio
import os
import tempfile
from codecs import BOM_UTF8
from collections.abc import Mapping
from hashlib import sha256
from io import StringIO
from pathlib import Path

from dotenv.parser import parse_stream

from infrastructure.logging import LogStage
from shared.errors import InvalidStateError

from .settings_store import SettingsStore


_BOM = BOM_UTF8


class DotenvSettingsStore(SettingsStore):
    """在指定的 dotenv 文件上读写模型设置。"""

    @staticmethod
    def _dotenv_line(name: str, value: str) -> str:
        """把环境变量名和值写成一整行 dotenv 文本。

        Args:
            name: 环境变量名。
            value: 要写入的值；空串表示清空。

        Returns:
            以单引号包裹、按 dotenv 规则转义过的一行文本。
        """
        escaped = value.replace("\\", "\\\\").replace("'", "\\'")
        return f"{name}='{escaped}'\n"

    def __init__(self, env_path: Path) -> None:
        """绑定需要读写的配置文件。
        """
        self._env_path = env_path.resolve()
        # 串行化"读版本 → 比较 → 替换"：两个保存请求若并行，会读到同一版本、
        # 各自通过校验，后写的那个把先写的覆盖掉。
        self._write_lock = asyncio.Lock()

    @LogStage("settings.dotenv.read")
    def read(self) -> tuple[dict[str, str | None], str]:
        """读取文件，返回键值和内容版本。

        文件不存在时按空文件处理。键名统一为大写，保留显式空值。

        Raises:
            InvalidStateError: 文件不可读、编码无效或含错误的 dotenv 行。
        """
        raw_bytes = self._read_bytes()
        return self._parse_values(self._decode_text(raw_bytes)), sha256(raw_bytes).hexdigest()

    async def write(self, expected_version: str, changes: Mapping[str, str]) -> tuple[dict[str, str | None], str]:
        """按版本原子写入指定键，返回写入后的键值和版本。

        其它行、注释、空行和键顺序保持不变；原文件带 BOM 时继续保留。

        Args:
            expected_version: 调用方读到的文件版本。
            changes: 环境变量名到新值；空串表示清空该键但保留键名。

        Returns:
            写入后的全部键值，以及新内容的版本号。

        Raises:
            InvalidStateError: 文件版本已变化，或写入失败。
        """
        async with self._write_lock:
            task = asyncio.create_task(asyncio.to_thread(self._write_if_unchanged, expected_version, changes))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                # 线程无法取消。必须等它写完再让出锁，否则下一个请求会读到旧版本、
                # 通过校验，把这次已经写下去的结果覆盖掉。
                try:
                    await task
                finally:
                    raise

    def _write_if_unchanged(
        self, expected_version: str, changes: Mapping[str, str],
    ) -> tuple[dict[str, str | None], str]:
        """在版本一致时把改动写回文件。

        Args:
            expected_version: 调用方读到的文件版本。
            changes: 环境变量名到新值。

        Returns:
            写入后的全部键值，以及新内容的版本号。

        Raises:
            InvalidStateError: 版本不一致、文件不可读或替换失败。
        """
        raw_bytes = self._read_bytes()
        text = self._decode_text(raw_bytes)
        # 版本比较必须与替换相邻：中间只要有人改过文件，这次写入就必须放弃。
        if sha256(raw_bytes).hexdigest() != expected_version:
            raise InvalidStateError("配置文件已被修改，请重新读取后保存")
        new_text = self._apply_changes(text, changes)
        new_bytes = (_BOM if raw_bytes.startswith(_BOM) else b"") + new_text.encode("utf-8")
        self._replace_file(new_bytes)
        return self._parse_values(new_text), sha256(new_bytes).hexdigest()

    def _replace_file(self, new_bytes: bytes) -> None:
        """先写临时文件并落盘，再整体替换目标文件。

        替换失败时原文件保持不变，临时文件被清理。

        Args:
            new_bytes: 要写入的完整文件内容。

        Raises:
            InvalidStateError: 创建、写入或替换任一步失败。
        """
        temp_path: Path | None = None
        file_handle = None
        try:
            descriptor, temp_name = tempfile.mkstemp(prefix=".settings-", dir=self._env_path.parent)
            temp_path = Path(temp_name)
            file_handle = os.fdopen(descriptor, "wb")
            if self._env_path.exists():
                # 替换会带走原文件的权限位，先复制过来。
                os.chmod(temp_path, self._env_path.stat().st_mode & 0o777)
            file_handle.write(new_bytes)
            file_handle.flush()
            # 先落盘再替换：否则断电可能留下一个空文件。
            os.fsync(file_handle.fileno())
            file_handle.close()
            file_handle = None
            os.replace(temp_path, self._env_path)
            temp_path = None
        except OSError:
            raise InvalidStateError("无法保存模型配置文件") from None
        finally:
            if file_handle is not None:
                file_handle.close()
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def _read_bytes(self) -> bytes:
        """读取文件原始字节。

        Returns:
            文件内容；文件不存在时为空字节。

        Raises:
            InvalidStateError: 文件存在但不可读。
        """
        try:
            return self._env_path.read_bytes()
        except FileNotFoundError:
            # 文件不存在按空文件处理：首次启动时还没有 .env，应当显示缺省值而不是报错。
            return b""
        except OSError:
            raise InvalidStateError("无法读取模型配置文件") from None

    @staticmethod
    def _decode_text(raw_bytes: bytes) -> str:
        """按 UTF-8 解码并去掉可能存在的 BOM。

        Raises:
            InvalidStateError: 内容不是合法的 UTF-8。
        """
        try:
            return raw_bytes.decode("utf-8-sig")
        except UnicodeError:
            raise InvalidStateError("无法读取模型配置文件") from None

    @staticmethod
    def _parse_values(text: str) -> dict[str, str | None]:
        """把文本解析成键值。

        Raises:
            InvalidStateError: 含无法解析的 dotenv 行。
        """
        file_values: dict[str, str | None] = {}
        for entry in parse_stream(StringIO(text)):
            if entry.error:
                raise InvalidStateError("无法读取模型配置文件")
            if entry.key is not None:
                # value 为 None 表示只写了键名没有等号；空串表示写了等号但没有值。同名键后者覆盖前者。
                file_values[entry.key.upper()] = entry.value
        return file_values

    @staticmethod
    def _apply_changes(text: str, changes: Mapping[str, str]) -> str:
        """把改动写进原文，保留其它行与顺序。

        Args:
            text: 原文件文本。
            changes: 环境变量名到新值。

        Returns:
            替换后的完整文本；原文里没有的键追加在末尾。

        Raises:
            InvalidStateError: 原文件含无法解析的 dotenv 行。
        """
        entries = list(parse_stream(StringIO(text)))
        if any(entry.error for entry in entries):
            raise InvalidStateError("无法读取模型配置文件")
        name_by_upper = {name.upper(): name for name in changes}
        output_lines: list[str] = []
        replaced: set[str] = set()
        for entry in entries:
            name = name_by_upper.get(entry.key.upper()) if entry.key else None
            if name is None:
                output_lines.append(entry.original.string)
                continue
            output_lines.append(DotenvSettingsStore._dotenv_line(name, changes[name]))
            replaced.add(name)
        if output_lines and not output_lines[-1].endswith(("\n", "\r")):
            output_lines[-1] += "\n"
        output_lines.extend(DotenvSettingsStore._dotenv_line(name, value) for name, value in changes.items() if name not in replaced)
        return "".join(output_lines)
