"""定义记忆索引和检索共用的稠密编码器端口。

索引写入调用 `encode_documents()`，检索查询调用 `encode_queries()`，使文档向量
与查询指令解耦。具体模型接入由同目录下的 `<机制>_encoder.py` 实现。
"""

from abc import ABC, abstractmethod
from collections.abc import Sequence


class DenseEncoder(ABC):
    """将记忆索引分区或检索查询编码为定长稠密向量。"""

    @property
    @abstractmethod
    def model_version(self) -> str:
        """返回编码模型与维度的唯一版本标识，用于区分不同向量空间。"""

    @property
    @abstractmethod
    def dimension(self) -> int:
        """返回单个稠密向量的维度长度。"""

    @abstractmethod
    async def encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """批量编码准备写入底库的文档文本。

        Args:
            texts: 待写入向量库的分区文本序列。

        Returns:
            与输入顺序和长度一致的稠密向量列表。
        """

    @abstractmethod
    async def encode_queries(
        self, texts: Sequence[str], *, instruct: str | None = None,
    ) -> list[list[float]]:
        """批量编码用于检索底库的查询文本。

        Args:
            texts: 查询文本序列。
            instruct: 可选的任务检索指令，仅作用于查询侧。

        Returns:
            与输入顺序和长度一致的稠密向量列表。
        """
