"""定义模型设置的配置文件存储端口。

设置服务读取保存值和版本，更新时传回预期版本及变更项。
具体实现负责检测并发修改和写回文件，环境覆盖与重启判断留给业务规则。
"""

from abc import ABC, abstractmethod
from collections.abc import Mapping


class SettingsStore(ABC):
    """提供模型设置对配置文件的读写能力。"""

    @abstractmethod
    def read(self) -> tuple[dict[str, str | None], str]:
        """返回同一份文件内容的键值和版本。

        Returns:
            大写键名到取值的映射（只有键名时取值为 None），以及内容的版本号。
        """
        ...

    @abstractmethod
    async def write(
        self, expected_version: str, changes: Mapping[str, str],
    ) -> tuple[dict[str, str | None], str]:
        """在版本一致时原子写入指定键，返回写入后的键值和版本。

        实现必须保证：版本比较与替换发生在同一段不可被打断的临界区里。

        Args:
            expected_version: 调用方读到的文件版本。
            changes: 大写环境变量键到新值；空串表示清空该键但保留键名。

        Returns:
            写入后的全部键值，以及新内容的版本号。

        Raises:
            InvalidStateError: 文件当前版本与 expected_version 不一致，或写入失败。
        """
        ...
